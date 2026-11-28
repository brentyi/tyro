"""Utilities for resolving types and forward references."""

from __future__ import annotations

import collections.abc
import dataclasses
import functools
import inspect
import io
import itertools
import sys
import types
import warnings
from typing import (
    IO,
    Any,
    BinaryIO,
    Callable,
    Dict,
    List,
    Literal,
    Optional,
    Sequence,
    Set,
    TextIO,
    Tuple,
    Type,
    TypeVar,
    Union,
    cast,
    overload,
)

from typing_extensions import (
    Annotated,
    ForwardRef,
    NoDefault,
    Self,
    TypeAliasType,
    get_args,
    get_origin,
    get_original_bases,
    get_protocol_members,
    get_type_hints,
    is_typeddict,
)

from . import _unsafe_cache, conf
from ._record import ValueRecord
from ._singleton import SubclassableAny, is_missing, is_sentinel
from ._typing_compat import (
    is_typing_annotated,
    is_typing_classvar,
    is_typing_final,
    is_typing_generic,
    is_typing_literal,
    is_typing_notrequired,
    is_typing_protocol,
    is_typing_readonly,
    is_typing_required,
    is_typing_typealiastype,
    is_typing_union,
)
from ._warnings import TyroWarning

UnionType = getattr(types, "UnionType", Union)
"""Same as types.UnionType, but points to typing.Union for older versions of
Python. types.UnionType was added in Python 3.10, and is created when the `X |
Y` syntax is used for unions."""

# `Type[T]` is used loosely throughout tyro as a stand-in for PEP 747's
# `TypeForm[T]`: it's accepted by pyright for arbitrary type forms (Annotated,
# unions, etc.) via microsoft/pyright#4298, and pragmatically conveys "any
# type expression" for runtime introspection. Switch to `TypeForm` once it
# lands in `typing` and is supported across checkers.
TypeOrCallable = TypeVar("TypeOrCallable", Type[Any], Callable)


class TyroTypeAliasBreadCrumb(ValueRecord):
    """A breadcrumb we can leave behind to track names of type aliases and
    `NewType` types. We can use type alias names to auto-populate
    subcommands."""

    _record_fields = ("name",)

    def __init__(self, name: str) -> None:
        self.name = name


def unwrap_origin_strip_extras(typ: TypeOrCallable) -> TypeOrCallable:
    """Returns the origin, ignoring typing.Annotated, of typ if it exists. Otherwise,
    returns typ."""
    typ = unwrap_annotated(typ)
    origin = get_origin(typ)

    if origin is not None:
        typ = origin

    return typ


def is_dataclass(cls: Union[Type, Callable]) -> bool:
    """Same as `dataclasses.is_dataclass`, but also handles generic aliases."""
    return dataclasses.is_dataclass(unwrap_origin_strip_extras(cls))  # type: ignore


_resolved_fields_cache = _unsafe_cache.make_cache()


def resolved_fields(cls: Type) -> List[Tuple[dataclasses.Field, Any]]:
    """Similar to dataclasses.fields(), but includes dataclasses.InitVar types and
    resolves forward references. Returns a list of (field, resolved type) tuples."""

    # The output depends only on `cls` if there are no type parameters in scope.
    cacheable = len(TypeParamResolver.param_assignments) == 0 and type(cls) is type
    if cacheable:
        cached = _resolved_fields_cache.get(cls)
        if cached is not None:
            return cached

    assert dataclasses.is_dataclass(cls)
    fields: List[Tuple[dataclasses.Field, Any]] = []
    annotations = get_type_hints_resolve_type_params(
        cast(Callable, cls), include_extras=True
    )
    for field in getattr(cls, "__dataclass_fields__").values():
        # Resolve forward references.
        typ = annotations[field.name]

        if type(typ) is not type:
            # Skip ClassVars. We check both the origin (for ClassVar[T]) and the
            # type itself (for bare ClassVar without a type parameter).
            if is_typing_classvar(get_origin(typ)) or is_typing_classvar(typ):
                continue

            # Unwrap InitVar types.
            if isinstance(typ, dataclasses.InitVar):
                typ = typ.type

        fields.append((field, typ))

    if cacheable:
        _resolved_fields_cache[cls] = fields
    return fields


def is_namedtuple(cls: Type) -> bool:
    return (
        isinstance(cls, type)
        and issubclass(cls, tuple)
        and hasattr(cls, "_fields")
        and hasattr(cls, "_asdict")
    )


TypeOrCallableOrNone = TypeVar("TypeOrCallableOrNone", Callable, Type[Any], None)

GenericAlias = getattr(types, "GenericAlias", None)
_LiteralAlias: Any = type(Literal[1])
if _LiteralAlias is type(List[int]):  # Python 3.8.
    _LiteralAlias = object()
_AnnotatedAlias = type(Annotated[int, None])
_STANDARD_ALIAS_TYPES: Set[Any] = {
    type(x)
    for x in (
        List[int],
        Tuple[int, ...],
        Union[int, str],
        Callable[[int], int],
        Literal[1],
        Annotated[int, None],
    )
}
"""Types of annotations that are never a `NewType` or `TypeAliasType`."""
if sys.version_info >= (3, 10):
    _STANDARD_ALIAS_TYPES.add(UnionType)


def resolve_newtype_and_aliases(
    typ: TypeOrCallableOrNone,
) -> TypeOrCallableOrNone:
    # Fast path for plain types and standard type aliases.
    if type(typ) is type or type(typ) in _STANDARD_ALIAS_TYPES:
        return typ

    # Handle type aliases, eg via the `type` statement in Python 3.12.
    if is_typing_typealiastype(type(typ)):
        typ_cast = cast(TypeAliasType, typ)
        return Annotated[  # type: ignore
            (
                cast(Any, resolve_newtype_and_aliases(typ_cast.__value__)),
                TyroTypeAliasBreadCrumb(typ_cast.__name__),
            )
        ]

    # We'll unwrap NewType annotations here; this is needed before issubclass
    # checks!
    #
    # `isinstance(x, NewType)` doesn't work because NewType isn't a class until
    # Python 3.10, so we instead do a duck typing-style check.
    return_name = None
    while hasattr(typ, "__name__") and hasattr(typ, "__supertype__"):
        if return_name is None:
            return_name = getattr(typ, "__name__")
        typ = resolve_newtype_and_aliases(getattr(typ, "__supertype__"))

    if return_name is not None:
        typ = Annotated[(typ, TyroTypeAliasBreadCrumb(return_name))]  # type: ignore

    return cast(TypeOrCallableOrNone, typ)


def narrow_subtypes(
    typ: TypeOrCallable,
    default_instance: Any,
) -> TypeOrCallable:
    """Type narrowing: if we annotate as Animal but specify a default instance of Cat,
    we should parse as Cat.

    This should generally only be applied to fields used as nested structures, not
    individual arguments/fields. (if a field is annotated as Union[int, str], and a
    string default is passed in, we don't want to narrow the type to always be
    strings!)"""

    typ = resolve_newtype_and_aliases(typ)

    if is_missing(default_instance):
        return typ

    try:
        potential_subclass = type(default_instance)

        if potential_subclass is type:
            # Don't narrow to `type`. This happens when the default instance is a class;
            # it doesn't really make sense to parse this case.
            return typ

        # The most common case.
        if potential_subclass is typ:
            return typ

        superclass = unwrap_annotated(typ)

        # For Python 3.10.
        if is_typing_union(get_origin(superclass)):
            return typ

        if superclass is Any or issubclass(potential_subclass, superclass):  # type: ignore
            if is_typing_annotated(get_origin(typ)):
                return Annotated[(potential_subclass,) + get_args(typ)[1:]]  # type: ignore
            typ = cast(TypeOrCallable, potential_subclass)
    except TypeError:
        # TODO: document where this TypeError can be raised, and reduce the amount of
        # code in it.
        pass

    return typ


def swap_type_using_confstruct(typ: TypeOrCallable) -> TypeOrCallable:
    """Swap types using the `constructor_factory` attribute from
    `tyro.conf.arg` and `tyro.conf.subcommand`. Runtime annotations are
    kept, but the type is swapped."""
    # Need to swap types.
    _, annotations = unwrap_annotated(typ, search_type="all")
    for anno in reversed(annotations):
        if (
            isinstance(
                anno,
                (
                    conf._confstruct._ArgConfig,
                    conf._confstruct._SubcommandConfig,
                ),
            )
            and anno.constructor_factory is not None
        ):
            return Annotated[(anno.constructor_factory(),) + annotations]  # type: ignore
    return typ


def narrow_collection_types(
    typ: TypeOrCallable, default_instance: Any
) -> TypeOrCallable:
    """Type narrowing for containers. Infers types of container contents."""

    # Can't narrow if we don't have a default value!
    if is_missing(default_instance):
        return typ

    # Fast path: we only narrow container types.
    if type(typ) is type and typ not in (list, set, tuple):
        return typ

    # We'll recursively narrow contained types too!
    def _get_type(val: Any) -> Type:
        return narrow_collection_types(type(val), val)

    args = get_args(typ)
    origin = get_origin(typ)

    # We should attempt to narrow if we see `list[Any]`, `tuple[Any]`,
    # `tuple[Any, ...]`, etc.
    if args == (Any,) or (origin is tuple and args == (Any, Ellipsis)):
        typ = origin  # type: ignore

    if typ in (list, Sequence, collections.abc.Sequence) and isinstance(
        default_instance, list
    ):
        if len(default_instance) == 0:
            return typ
        typ = List[Union[tuple(map(_get_type, default_instance))]]  # type: ignore
    elif typ in (set, Sequence, collections.abc.Sequence) and isinstance(
        default_instance, set
    ):
        if len(default_instance) == 0:
            return typ
        typ = Set[Union[tuple(map(_get_type, default_instance))]]  # type: ignore
    elif typ in (tuple, Sequence, collections.abc.Sequence) and isinstance(
        default_instance, tuple
    ):
        if len(default_instance) == 0:
            return typ
        default_types = tuple(map(_get_type, default_instance))
        if len(set(default_types)) == 1:
            typ = Tuple[default_types[0], Ellipsis]  # type: ignore
        else:
            typ = Tuple[default_types]  # type: ignore
    elif (
        origin is tuple
        and isinstance(default_instance, tuple)
        and len(args) == len(default_instance)
    ):
        typ = Tuple[
            tuple(
                _get_type(val_i) if typ_i is Any else typ_i
                for typ_i, val_i in zip(args, default_instance)
            )
        ]  # type: ignore
    return cast(TypeOrCallable, typ)


MetadataType = TypeVar("MetadataType")


@overload
def unwrap_annotated(
    typ: TypeOrCallable,
    search_type: Type[MetadataType],
) -> Tuple[TypeOrCallable, Tuple[MetadataType, ...]]: ...


@overload
def unwrap_annotated(
    typ: TypeOrCallable,
    search_type: Literal["all"],
) -> Tuple[TypeOrCallable, Tuple[Any, ...]]: ...


@overload
def unwrap_annotated(
    typ: TypeOrCallable,
    search_type: None = None,
) -> TypeOrCallable: ...


def unwrap_annotated(
    typ: TypeOrCallable,
    search_type: Union[Type[MetadataType], Literal["all"], object, None] = None,
) -> Union[Tuple[TypeOrCallable, Tuple[MetadataType, ...]], TypeOrCallable]:
    """Helper for parsing typing.Annotated types.

    Examples:
    - int, int => (int, ())
    - Annotated[int, 1], int => (int, (1,))
    - Annotated[int, "1"], int => (int, ())
    """

    # Fast path for plain types.
    # Note: isinstance(typ, type) filters out Annotated types automatically,
    # since Annotated[X] returns a typing._AnnotatedAlias, not a type.
    if isinstance(typ, type):  # Includes list[int], etc for Python<=3.10.
        # When search_type is None, we don't care about __tyro_markers__, so
        # we can return immediately for all plain types.
        if search_type is None:
            return typ
        elif not hasattr(typ, "__tyro_markers__"):
            return typ, ()

    # Fast path for Annotated types.
    if type(typ) is _AnnotatedAlias and "__tyro_markers__" not in typ.__dict__:
        origin: Any = typ.__origin__  # type: ignore
        if search_type is None:
            return origin
        metadata: Tuple[Any, ...] = typ.__metadata__  # type: ignore
        if hasattr(origin, "__tyro_markers__"):
            metadata = metadata + tuple(origin.__tyro_markers__)
        if search_type == "all":
            return origin, metadata
        return origin, tuple([x for x in metadata if isinstance(x, search_type)])  # type: ignore

    # Fast path for other standard types, like unions.
    if type(typ) in _STANDARD_ALIAS_TYPES and "__tyro_markers__" not in getattr(
        typ, "__dict__", ()
    ):
        origin = getattr(typ, "__origin__", None)
        if (
            type(typ) is not _AnnotatedAlias
            and not is_typing_final(origin)
            and not is_typing_readonly(origin)
        ):
            return typ if search_type is None else (typ, ())

    # Unwrap aliases defined using Python 3.12's `type` syntax.
    typ = resolve_newtype_and_aliases(typ)

    # `Final` and `ReadOnly` types are ignored in tyro.
    orig = get_origin(typ)
    while is_typing_final(orig) or is_typing_readonly(orig):
        typ = get_args(typ)[0]
        orig = get_origin(typ)

    # Don't search for any annotations.
    if search_type is None:
        if not hasattr(typ, "__metadata__"):
            return typ
        else:
            return get_args(typ)[0]

    # Check for __tyro_markers__ from @configure. Use `__dict__` instead of
    # getattr() to prevent inheritance.
    if hasattr(typ, "__dict__") and "__tyro_markers__" in typ.__dict__:
        targets = tuple(
            x
            for x in typ.__dict__["__tyro_markers__"]
            if search_type == "all" or isinstance(x, search_type)  # type: ignore
        )
    else:
        targets = ()

    assert isinstance(targets, tuple)
    if not hasattr(typ, "__metadata__"):
        return typ, targets  # type: ignore

    args = get_args(typ)
    assert len(args) >= 2

    # Look through metadata for desired metadata type.
    targets += tuple(
        x
        for x in targets + args[1:]
        if search_type == "all" or isinstance(x, search_type)  # type: ignore
    )

    # Check for __tyro_markers__ in unwrapped type.
    if hasattr(args[0], "__tyro_markers__"):
        targets += tuple(
            x
            for x in getattr(args[0], "__tyro_markers__")
            if search_type == "all" or isinstance(x, search_type)  # type: ignore
        )
    return args[0], targets  # type: ignore


def _hashable_in(obj: Any, container: Dict[Any, Any]) -> bool:
    """Returns `obj in container`, or `False` if `obj` isn't hashable. `Annotated[]`
    types aren't hashable when their metadata isn't."""
    try:
        return obj in container
    except TypeError:
        return False


_resolve_params_cache = _unsafe_cache.make_cache()
_NOT_CACHED: Any = object()


_is_closed_cache: Dict[Any, bool] = _unsafe_cache.make_cache()
"""Maps type annotations, by identity, to whether they're unaffected by resolution."""


def _has_constructor_config(metadata: Tuple[Any, ...]) -> bool:
    return any(
        isinstance(x, (conf._confstruct._ArgConfig, conf._confstruct._SubcommandConfig))
        and x.constructor_factory is not None
        for x in metadata
    )


def is_closed(typ: Any, ignore_constructors: bool = False) -> bool:
    """Conservative check for whether an annotation is unaffected by resolution, in any
    context. This means that it's free of type parameters, aliases, and custom
    constructors."""
    cls = type(typ)
    if cls is type or (isinstance(typ, type) and not hasattr(typ, "__args__")):
        return ignore_constructors or not hasattr(typ, "__tyro_markers__")

    if not ignore_constructors:
        out = _is_closed_cache.get(_unsafe_cache.id_key(typ))
        if out is not None:
            return out

    if cls is _LiteralAlias:
        out = True
    elif cls is _AnnotatedAlias:
        out = is_closed(typ.__origin__, ignore_constructors) and (
            ignore_constructors
            or (
                "__tyro_markers__" not in typ.__dict__
                and not hasattr(typ.__origin__, "__tyro_markers__")
                and not _has_constructor_config(typ.__metadata__)
            )
        )
    elif cls is GenericAlias:
        out = isinstance(typ.__origin__, type) and all(
            is_closed(arg, ignore_constructors) for arg in typ.__args__
        )
    elif cls in _STANDARD_ALIAS_TYPES:
        out = all([is_closed(arg, ignore_constructors) for arg in typ.__args__])
    elif cls is types.FunctionType:
        out = not hasattr(typ, "__supertype__") and (
            ignore_constructors or not hasattr(typ, "__tyro_markers__")
        )
    else:
        out = typ is Any or typ is Ellipsis

    if not ignore_constructors:
        _is_closed_cache[_unsafe_cache.id_key(typ)] = out
    return out


class _ParamAssignments:
    """Descriptor for accessing the type parameter assignments of the current thread."""

    _local = _unsafe_cache.make_thread_local_stack()

    def __get__(self, *_: Any) -> List[Dict[TypeVar, Type[Any]]]:
        return self._local.stack


class TypeParamResolver:
    param_assignments = _ParamAssignments()

    @classmethod
    def get_assignment_context(cls, typ: TypeOrCallable) -> TypeParamAssignmentContext:
        """Context manager for resolving type parameters."""
        typ, type_from_typevar = resolve_generic_types(typ)
        return TypeParamAssignmentContext(typ, type_from_typevar)

    @staticmethod
    def resolve_params_and_aliases(
        typ: TypeOrCallable,
        seen: set[Any] | None = None,
        ignore_confstruct: bool = False,
    ) -> TypeOrCallable:
        """Apply type parameter assignments based on the current context."""

        if not ignore_confstruct:
            if is_closed(typ):
                return typ

            # Fast path for type parameters that are bound to simple types.
            if isinstance(typ, TypeVar):
                for type_from_typevar in reversed(TypeParamResolver.param_assignments):
                    if typ in type_from_typevar:
                        resolved: Any = type_from_typevar[typ]
                        if is_closed(resolved):
                            return resolved
                        break

        # Search for cycles.
        if seen is None:
            # Share work between fields with the same annotation.
            if len(TypeParamResolver.param_assignments) == 0 and not ignore_confstruct:
                key = _unsafe_cache.type_key(typ)
                cached = _resolve_params_cache.get(key, _NOT_CACHED)
                if cached is not _NOT_CACHED:
                    return cached
                out = TypeParamResolver._resolve_and_mark_closed(typ, set())
                _resolve_params_cache[key] = out
                return out
            seen = set()
        else:
            try:
                if typ in seen:
                    # Found a cycle. We don't (currently) support recursive types.
                    return typ
                seen.add(typ)
            except TypeError:
                # Annotated[] types can have unhashable metadata.
                pass

        # Resolve types recursively.
        if ignore_confstruct:
            return TypeParamResolver._resolve_type_params(
                typ, seen=seen, ignore_confstruct=True
            )
        return TypeParamResolver._resolve_and_mark_closed(typ, seen)

    @staticmethod
    def _resolve_and_mark_closed(typ: TypeOrCallable, seen: set[Any]) -> TypeOrCallable:
        """Resolve a type, and keep track of results that don't need to be resolved
        again. This makes sure that custom constructors are only applied once."""
        out = TypeParamResolver._resolve_type_params(
            typ, seen=seen, ignore_confstruct=False
        )
        if out is not typ and is_closed(out, ignore_constructors=True):
            _is_closed_cache[_unsafe_cache.id_key(out)] = True
        return out

    @staticmethod
    def _resolve_type_params(
        typ: TypeOrCallable,
        seen: set[Any],
        ignore_confstruct: bool,
    ) -> TypeOrCallable:
        """Implementation of resolve_type_params(), which doesn't consider cycles."""
        # Handle aliases.
        if not ignore_confstruct:
            typ = swap_type_using_confstruct(typ)
        typ = resolve_newtype_and_aliases(typ)
        if GenericAlias is not None and isinstance(typ, GenericAlias):
            type_params = getattr(typ, "__type_params__", ())
            # The __len__ check is for a bug in Python 3.12.0:
            # https://github.com/brentyi/tyro/issues/235
            if hasattr(type_params, "__len__") and len(type_params) != 0:
                type_from_typevar = {}
                for k, v in zip(type_params, get_args(typ)):
                    type_from_typevar[k] = TypeParamResolver._resolve_type_params(
                        v, seen=seen, ignore_confstruct=ignore_confstruct
                    )
                typ = typ.__value__  # type: ignore
                with TypeParamAssignmentContext(typ, type_from_typevar):
                    return TypeParamResolver._resolve_type_params(
                        typ, seen=seen, ignore_confstruct=ignore_confstruct
                    )

        # Search for type parameter assignments.
        for type_from_typevar in reversed(TypeParamResolver.param_assignments):
            if _hashable_in(typ, type_from_typevar):
                resolved = type_from_typevar[typ]  # type: ignore
                # The binding may itself be (or contain) another TypeVar, for
                # example with chained PEP 696 defaults like
                # `V = TypeVar("V", default=K)`. Recursively resolve it through
                # the active assignment maps so that we end up with a concrete
                # type. `resolve_params_and_aliases()` handles cycle detection
                # (e.g. a TypeVar that resolves to itself) via `seen`.
                if resolved is not typ:
                    resolved = TypeParamResolver.resolve_params_and_aliases(
                        resolved, seen=seen, ignore_confstruct=ignore_confstruct
                    )
                if resolved is typ:
                    # The assignment map made no progress: either an identity
                    # binding (e.g. the sibling context for `Pair[float, V]`
                    # maps the free `V` to itself) or a cycle that bounced back
                    # (e.g. `Pair[V, K]` maps `K -> V -> K`). Try enclosing
                    # scopes, then fall through to the PEP 696 default /
                    # bound / constraint handling below, as if unbound.
                    continue
                return resolved  # type: ignore

        # Found a TypeVar that isn't bound.
        # Note: In Python 3.8, Unpack[TypedDict] incorrectly passes isinstance(typ, TypeVar).
        # We exclude types with an origin (like Unpack[...]) since they should be handled
        # by the get_args() code path below.
        if isinstance(cast(Any, typ), TypeVar) and get_origin(typ) is None:
            # Check for TypeVar default (PEP 696, available via typing_extensions).
            default = getattr(typ, "__default__", NoDefault)
            # If __default__ exists and is not the NoDefault sentinel, use it.
            if default is not NoDefault:
                # The default may itself be (or contain) another TypeVar, for
                # example `V = TypeVar("V", default=K)`. Resolve it recursively
                # through the active assignment maps so a chained default like
                # `K` gets bound to its concrete type. Cycles are guarded by
                # `seen` in `resolve_params_and_aliases()`.
                if default is typ:
                    return default  # type: ignore
                return TypeParamResolver.resolve_params_and_aliases(
                    default,  # type: ignore
                    seen=seen,
                    ignore_confstruct=ignore_confstruct,
                )

            bound = getattr(typ, "__bound__", None)
            if bound is not None:
                # Try to infer type from TypeVar bound.
                warnings.warn(
                    f"Could not resolve type parameter {typ}. Type parameter resolution is not always possible in @staticmethod or @classmethod.",
                    category=TyroWarning,
                )
                return bound

            constraints = getattr(typ, "__constraints__", ())
            if len(constraints) > 0:
                # Try to infer type from TypeVar constraints.
                warnings.warn(
                    f"Could not resolve type parameter {typ}. Type parameter resolution is not always possible in @staticmethod or @classmethod.",
                    category=TyroWarning,
                )
                return Union[constraints]  # type: ignore

            warnings.warn(
                f"Could not resolve type parameter {typ}. Type parameter resolution is not always possible in @staticmethod or @classmethod.",
                category=TyroWarning,
            )
            return Any  # type: ignore

        args = get_args(typ)
        if len(args) > 0:
            origin = get_origin(typ)
            callable_was_flattened = False

            # Filter args based on type.
            #
            # For Annotated types, we only process the first arg (the actual type),
            # not the metadata. The metadata will be preserved automatically by
            # copy_with() later.
            args_to_process = args
            if is_typing_annotated(origin):
                args_to_process = args[:1]
            if origin is collections.abc.Callable and isinstance(
                args_to_process[0], list
            ):
                args_to_process = tuple(args_to_process[0]) + args_to_process[1:]
                callable_was_flattened = True

            # Substitute type parameters if we're in a generic context.
            if len(TypeParamResolver.param_assignments) == 0:
                new_args_list = args_to_process
            else:
                new_args_list = []
                for x in args_to_process:
                    for type_from_typevar in reversed(
                        TypeParamResolver.param_assignments
                    ):
                        if _hashable_in(x, type_from_typevar):
                            x = type_from_typevar[x]
                            break
                    new_args_list.append(x)

            # For a parameterized generic class like `Entry[int]`, the args are
            # the bindings for the origin class's own type parameters. We push an
            # assignment context mapping those parameters to the args before
            # resolving them, so that a chained PEP 696 default (e.g.
            # `V = TypeVar("V", default=K)`, where `Entry[int].__args__` is
            # `(int, ~K)`) resolves the trailing `~K` against its sibling binding
            # `K -> int` rather than falling back to `K`'s own default.
            sibling_context: Optional[TypeParamAssignmentContext] = None
            if origin is not None:
                origin_params = getattr(origin, "__parameters__", None)
                if (
                    origin_params is not None
                    and hasattr(origin_params, "__len__")
                    and len(origin_params) == len(new_args_list)
                    and len(origin_params) > 0
                    # Only do this for user-defined generic classes, not builtin
                    # containers like list/dict/tuple (whose origins don't carry
                    # meaningful TypeVar parameters here).
                    and all(isinstance(cast(Any, p), TypeVar) for p in origin_params)
                ):
                    # Only bind parameters that aren't already bound by an
                    # enclosing scope. A sibling binding exists to fill in an
                    # origin parameter (e.g. a chained PEP 696 default) that has
                    # no other source; it must NOT shadow a binding from an outer
                    # generic. This matters when a TypeVar *object* is reused
                    # across scopes: e.g. `OuterNest[str]` with a field
                    # `Pair[int, List[T]]` would otherwise rebind the shared `T`
                    # to `int` while resolving the inner `List[T]`, instead of
                    # keeping the enclosing `T -> str`.
                    already_bound: Set[TypeVar] = set()
                    for assignment_map in TypeParamResolver.param_assignments:
                        already_bound.update(assignment_map.keys())
                    sibling_assignments = {
                        p: a
                        for p, a in zip(origin_params, new_args_list)
                        if p not in already_bound
                    }
                    if sibling_assignments:
                        sibling_context = TypeParamAssignmentContext(
                            typ, sibling_assignments
                        )

            # Recursively resolve type parameters and aliases in the arguments.
            # We copy `seen` for each arg to prevent sibling args from interfering
            # with each other's cycle detection.
            def _resolve_new_args() -> Tuple[Any, ...]:
                return tuple(
                    TypeParamResolver.resolve_params_and_aliases(
                        x, seen=seen.copy() if len(new_args_list) > 1 else seen
                    )
                    for x in new_args_list
                )

            if sibling_context is not None:
                with sibling_context:
                    new_args = _resolve_new_args()
            else:
                new_args = _resolve_new_args()

            # Early return if nothing changed.
            if new_args == args_to_process:
                return typ

            # Standard generic aliases have a `copy_with()`!
            if origin is UnionType:
                return Union[new_args]  # type: ignore
            elif hasattr(typ, "copy_with"):
                # typing.List, typing.Dict, etc.
                # `.copy_with((a, b, c, d))` on a Callable type will return `Callable[[a, b, c], d]`.
                return typ.copy_with(new_args)  # type: ignore
            elif callable_was_flattened:
                # Special handling for collections.abc.Callable: need to unflatten args
                # that were flattened above on lines 451-453.
                #
                # Restore the original format: [param_types..., return_type] -> [[param_types...], return_type]
                param_types = new_args[:-1]
                return_type = new_args[-1]
                final_args = (list(param_types), return_type)
                assert origin is not None
                return origin[final_args]
            else:
                # list[], dict[], etc.
                assert origin is not None
                return origin[new_args]

        return typ  # type: ignore


class TypeParamAssignmentContext:
    def __init__(
        self,
        origin_type: TypeOrCallable,
        type_from_typevar: Dict[TypeVar, Type[Any]],
    ):
        # `Any` is needed for mypy...
        self.origin_type: Any = origin_type
        self.type_from_typevar = type_from_typevar

    def __enter__(self):
        if len(self.type_from_typevar) > 0:
            TypeParamResolver.param_assignments.append(self.type_from_typevar)

    def __exit__(self, exc_type, exc_value, traceback):
        if len(self.type_from_typevar) > 0:
            TypeParamResolver.param_assignments.pop()


def expand_union_types(typ: TypeOrCallable, default_instance: Any) -> TypeOrCallable:
    """Expand union types if necessary.

    This is a shim for failing more gracefully when we we're given a Union type that
    doesn't match the default value.

    In this case, we raise a warning, then add the type of the default value to the
    union. Loosely motivated by: https://github.com/brentyi/tyro/issues/20
    """
    if not is_typing_union(get_origin(typ)):
        return typ

    options = get_args(typ)
    options_unwrapped = [unwrap_origin_strip_extras(o) for o in options]

    try:
        # Skip expansion for sentinel values like EXCLUDE_FROM_CALL (from TypedDict
        # total=False), MISSING, and MISSING_NONPROP. These are not actual default
        # values and should not be added to the union type.
        if not is_sentinel(default_instance) and not any(
            isinstance_with_fuzzy_numeric_tower(default_instance, o) is not False
            for o in options_unwrapped
        ):
            warnings.warn(
                f"{type(default_instance)} does not match any type in Union:"
                f" {options_unwrapped}",
                category=TyroWarning,
            )
            return Union[options + (type(default_instance),)]  # type: ignore
    except TypeError:
        pass

    return typ


def isinstance_with_fuzzy_numeric_tower(
    obj: Any, classinfo: Type
) -> Union[bool, Literal["~"]]:
    """
    Enhanced version of isinstance() that returns:
    - True: if object is exactly of the specified type
    - "~": if object follows numeric tower rules but isn't exact type
    - False: if object is not of the specified type or numeric tower rules don't apply

    Examples:
    >>> enhanced_isinstance(3, int)       # Returns True
    >>> enhanced_isinstance(3, float)     # Returns "~"
    >>> enhanced_isinstance(True, int)    # Returns "~"
    >>> enhanced_isinstance(3, bool)      # Returns False
    >>> enhanced_isinstance(True, bool)   # Returns True
    """
    # Handle exact match first
    if isinstance(obj, classinfo):
        return True

    # Handle numeric tower cases
    if isinstance(obj, bool):
        if classinfo in (int, float, complex):
            return "~"
    elif isinstance(obj, int) and not isinstance(obj, bool):  # explicit bool check
        if classinfo in (float, complex):
            return "~"
    elif isinstance(obj, float):
        if classinfo is complex:
            return "~"

    return False


NoneType = type(None)


def resolve_generic_types(
    typ: TypeOrCallable,
) -> Tuple[TypeOrCallable, Dict[TypeVar, Type[Any]]]:
    """If the input is a class: no-op. If it's a generic alias: returns the origin
    class, and a mapping from typevars to concrete types."""

    # Fast path: plain classes without any type parameters.
    if (
        type(typ) is type
        and not hasattr(typ, "__parameters__")
        and not hasattr(typ, "__self__")
        and not hasattr(typ, "__pydantic_generic_metadata__")
    ):
        return typ, {}

    annotations: Tuple[Any, ...] = ()
    if is_typing_annotated(get_origin(typ)):
        # ^We need this `if` statement for an obscure edge case: when `cls` is a
        # function with `__tyro_markers__` set, we don't want/need to return
        # Annotated[func, markers].
        typ, annotations = unwrap_annotated(typ, "all")

    # Apply shims to convert from types.UnionType to typing.Union, list to
    # typing.List, etc.
    typ = resolve_newtype_and_aliases(typ)

    # We'll ignore NewType when getting the origin + args for generics.
    origin_cls = get_origin(typ)
    type_from_typevar: Dict[TypeVar, Type[Any]] = {}

    # Support typing.Self.
    # We'll do this by pretending that `Self` is a TypeVar...
    if hasattr(typ, "__self__"):
        self_type = getattr(typ, "__self__")
        if inspect.isclass(self_type):
            type_from_typevar[cast(TypeVar, Self)] = self_type  # type: ignore
        else:
            type_from_typevar[cast(TypeVar, Self)] = self_type.__class__  # type: ignore

    # Support pydantic: https://github.com/pydantic/pydantic/issues/3559
    pydantic_generic_metadata = getattr(typ, "__pydantic_generic_metadata__", None)
    is_pydantic_generic = False
    if pydantic_generic_metadata is not None:
        args = pydantic_generic_metadata.get("args", ())
        origin_typ = pydantic_generic_metadata.get("origin", None)
        parameters = getattr(origin_typ, "__pydantic_generic_metadata__", {}).get(
            "parameters", ()
        )
        if len(parameters) == len(args):
            is_pydantic_generic = True
            type_from_typevar.update(dict(zip(parameters, args)))

    if (
        not is_pydantic_generic
        and origin_cls is not None
        and hasattr(origin_cls, "__parameters__")
        and hasattr(origin_cls.__parameters__, "__len__")
    ):
        typevars = origin_cls.__parameters__
        typevar_values = get_args(typ)
        assert len(typevars) == len(typevar_values)
        typ = origin_cls
        type_from_typevar.update(dict(zip(typevars, typevar_values)))

    if len(annotations) == 0:
        return typ, type_from_typevar
    else:
        return (
            Annotated[(typ, *annotations)],  # type: ignore
            type_from_typevar,
        )


_type_hints_cache = _unsafe_cache.make_cache()


def get_type_hints_resolve_type_params(
    obj: Callable[..., Any],
    include_extras: bool = False,
) -> Dict[str, Any]:
    """Variant of `typing.get_type_hints()` that resolves type parameters."""
    # The output depends only on `obj` if there are no type parameters in scope.
    if len(TypeParamResolver.param_assignments) == 0:
        key = (_unsafe_cache.type_key(obj), include_extras)
        out = _type_hints_cache.get(key)
        if out is None:
            out = _get_type_hints_resolve_type_params(obj, include_extras)
            _type_hints_cache[key] = out
        return dict(out)
    return _get_type_hints_resolve_type_params(obj, include_extras)


def _get_type_hints_resolve_type_params(
    obj: Callable[..., Any],
    include_extras: bool,
) -> Dict[str, Any]:
    if not inspect.isclass(obj):
        if inspect.ismethod(obj):
            bound_instance = getattr(obj, "__self__")
            if inspect.isclass(bound_instance):
                # Class method.
                cls = bound_instance
            else:
                # Instance method.
                if hasattr(bound_instance, "__orig_class__"):
                    # Generic class with bound type parameters.
                    cls = bound_instance.__orig_class__
                else:
                    # No bound type parameters.
                    cls = bound_instance.__class__
            del bound_instance
            unbound_func = getattr(obj, "__func__")
            unbound_func_name = unbound_func.__name__

            # Get class that method was defined in.
            unbound_func_context_cls = None
            for base_cls in cls.mro():
                if unbound_func_name in base_cls.__dict__:
                    unbound_func_context_cls = base_cls
                    break
            assert unbound_func_context_cls is not None

            # Recursively resolve type parameters, until we reach the class
            # that the method is defined in.
            #
            # This is very similar to the type parameter resolution logic that
            # we use for __init__ methods in _fields.py.
            #
            # We should consider refactoring.
            def get_hints_for_bound_method(cls) -> Dict[str, Any]:
                typevar_context = TypeParamResolver.get_assignment_context(cls)
                cls = typevar_context.origin_type
                with typevar_context:
                    if cls is unbound_func_context_cls:
                        return get_type_hints_resolve_type_params(
                            unbound_func, include_extras=include_extras
                        )
                    for base_cls in get_original_bases(cls):
                        if not issubclass(
                            unwrap_origin_strip_extras(base_cls),
                            unbound_func_context_cls,
                        ):
                            continue
                        return get_hints_for_bound_method(
                            TypeParamResolver.resolve_params_and_aliases(base_cls)
                        )

                assert False, (
                    "Could not find base class containing method definition. This is likely a bug in tyro."
                )

            out = get_hints_for_bound_method(cls)
            return out
        else:
            # Normal function.
            raw_hints = _get_simple_function_hints(obj) if include_extras else None
            if raw_hints is None:
                raw_hints = _get_type_hints_backported_syntax(obj, include_extras)
            return {
                k: TypeParamResolver.resolve_params_and_aliases(v)
                for k, v in raw_hints.items()
            }

    # Fast path: there are no type parameters.
    raw_hints = _get_simple_class_hints(obj) if include_extras else None
    if raw_hints is not None:
        return {
            k: TypeParamResolver.resolve_params_and_aliases(v)
            for k, v in raw_hints.items()
        }

    # Get type parameter contexts for all superclasses.
    context_from_origin_type: dict[Any, TypeParamAssignmentContext] = {}

    def recurse_superclass_context(obj: Any) -> None:
        origin_cls = get_origin(obj)
        if (
            is_typing_generic(origin_cls)
            or is_typing_protocol(origin_cls)
            or obj is object
        ):
            return
        context = TypeParamResolver.get_assignment_context(obj)
        if context.origin_type in context_from_origin_type:
            # Already visited. This should be compatible with diamond
            # inheritance patterns like:
            #
            #   object
            #      |
            #      A
            #     / \
            #    B   C
            #     \ /
            #      D
            #
            # A will be visited twice. For consistency with the mro, only the
            # earlier visit will be used. This is relevant when `A` is a
            # parameterized type (A[T]).
            return
        context_from_origin_type[context.origin_type] = context

        try:
            bases = get_original_bases(context.origin_type)
        except TypeError:
            # For example, `TypedDict`.
            return

        # Substitution for forwarded type parameters; if we have:
        #     class A[T](Base[T]): ...
        # and we're resolving A[int], the base class should be treated as Base[int].
        #
        # We set `ignore_confstruct=True` to avoid swapping types from
        # `tyro.conf.arg` and `tyro.conf.subcommand`'s `constructor_factory`
        # attributes, which might be applied using the `@tyro.conf.configure`
        # decorator. These attributes should be ignored when traversing
        # inheritance hierarchies.
        with context:
            resolved_bases = [
                TypeParamResolver.resolve_params_and_aliases(
                    base, ignore_confstruct=True
                )
                for base in bases
            ]

        # Recursively resolve type parameters for all bases.
        for base in resolved_bases:  # type: ignore
            recurse_superclass_context(base)

    recurse_superclass_context(obj)

    # Next, we'll resolve type parameters for each class in the mro. We go in
    # reverse order to ensure that earlier classes take precedence.
    out = {}
    for origin_type in reversed(obj.mro()):
        if origin_type not in context_from_origin_type:
            continue

        raw_hints = (
            _get_own_hints(origin_type)
            if include_extras
            # These can have annotations that aren't their own.
            and not hasattr(origin_type, "__pydantic_generic_metadata__")
            and not is_typeddict(origin_type)
            else None
        )
        if raw_hints is None:
            raw_hints = _get_type_hints_backported_syntax(
                origin_type, include_extras=include_extras
            )

        # Explicit version check avoids an edge case for inherited generics.
        # Specifically: tests/test_nested.py::test_generic_inherited

        # if "__annotations__" in origin_type.__dict__:
        if sys.version_info < (3, 14):
            # Python 3.8~3.13.
            keys = set(origin_type.__dict__.get("__annotations__", {}).keys())
        elif hasattr(origin_type, "__annotations__"):
            # Python 3.14.
            keys = set(getattr(origin_type, "__annotations__").keys())
        else:
            keys = set()

        # Pydantic generics need special handling.
        pydantic_generic_metadata = getattr(
            origin_type, "__pydantic_generic_metadata__", None
        )
        if pydantic_generic_metadata is not None:
            keys = keys | set(
                getattr(
                    pydantic_generic_metadata.get("origin", None), "__annotations__", ()
                )
            )

        with context_from_origin_type[origin_type]:
            out.update(
                {
                    k: TypeParamResolver.resolve_params_and_aliases(v)
                    for k, v in raw_hints.items()
                    if k in keys
                }
            )

    return out


def _get_simple_class_hints(cls: Type[Any]) -> Dict[str, Any] | None:
    """Get annotations for a class without any generics in its MRO, and with annotations
    that don't contain any forward references. Returns `None` if these conditions aren't
    satisfied.

    Evaluating annotations with `typing.get_type_hints()` is comparatively slow, and
    unnecessary here."""
    out: Dict[str, Any] = {}
    for base in reversed(cls.__mro__):
        base_dict = base.__dict__
        if (
            "__orig_bases__" in base_dict
            or base_dict.get("__type_params__")
            or base_dict.get("__parameters__")
            or "__pydantic_generic_metadata__" in base_dict
            or "__self__" in base_dict
        ):
            # TypedDict and NamedTuple also have `__orig_bases__`, but it's OK for these
            # to use the slow path.
            return None
        hints = _get_own_hints(base)
        if hints is None:
            return None
        out.update(hints)
    return out


def _get_own_hints(cls: Type[Any]) -> Dict[str, Any] | None:
    """Get annotations that are defined directly in a class body, without evaluating any
    of its parents. Returns `None` if `typing.get_type_hints()` should be used instead."""
    if sys.version_info < (3, 14):
        annotations = cls.__dict__.get("__annotations__")
    else:
        try:
            annotations = cls.__annotations__
        except Exception:
            return None
    if not annotations:
        return {}

    if getattr(cls, "__no_type_check__", False):
        return None

    module = sys.modules.get(cls.__module__, None)
    return _evaluate_annotations(
        annotations,
        {} if module is None else module.__dict__,
        # PEP 695 type parameters take precedence over names in the module.
        {**_type_param_localns(cls), **cls.__dict__},
    )


def _get_simple_function_hints(func: Any) -> Dict[str, Any] | None:
    """Same as `_get_simple_class_hints()`, but for functions."""
    if sys.version_info < (3, 11):  # Implicit Optional[].
        return None
    if type(func) is not types.FunctionType or hasattr(func, "__wrapped__"):
        return None
    if getattr(func, "__type_params__", ()) or hasattr(func, "__no_type_check__"):
        return None

    try:
        annotations = func.__annotations__
    except Exception:  # Forward references in Python 3.14.
        return None
    return _evaluate_annotations(annotations, func.__globals__, {})


def _evaluate_annotations(
    annotations: Dict[str, Any], globalns: Dict[str, Any], localns: Dict[str, Any]
) -> Dict[str, Any] | None:
    """Evaluate annotations, if this is simple to do. Returns `None` otherwise."""
    out: Dict[str, Any] = {}
    for name, annotation in annotations.items():
        if type(annotation) is str:
            annotation = _evaluate_string_annotation(annotation, globalns, localns)
        if annotation is None:
            annotation = NoneType
        if not _is_fully_evaluated(annotation):
            return None
        out[name] = annotation
    return out


@functools.lru_cache(maxsize=1024)
def _compile_annotation(annotation: str) -> types.CodeType | None:
    try:
        return compile(annotation, "<string>", "eval")
    except SyntaxError:
        return None


def _evaluate_string_annotation(
    annotation: str, globalns: Dict[str, Any], localns: Dict[str, Any]
) -> Any:
    """Evaluate a string annotation. If anything is out of the ordinary, we return the
    original string to indicate that `typing.get_type_hints()` should be used instead."""
    code = _compile_annotation(annotation.strip())
    # For simplicity, we skip annotations that contain names from the local scope.
    if code is None or any(name in localns for name in code.co_names):
        return annotation
    try:
        out = eval(code, globalns)
    except Exception:
        return annotation
    return NoneType if out is None else out


def _is_fully_evaluated(typ: Any) -> bool:
    """Conservative check for if an annotation contains any forward references."""
    if type(typ) is type:
        return True
    if isinstance(typ, type) and not hasattr(typ, "__args__"):
        return True
    cls = type(typ)
    if cls not in _STANDARD_ALIAS_TYPES and cls is not GenericAlias:
        return typ is Any or typ is Ellipsis or isinstance(typ, TypeVar)
    if cls is _LiteralAlias:
        return True
    if cls is _AnnotatedAlias:
        return _is_fully_evaluated(typ.__origin__)
    if sys.version_info < (3, 11) and cls is GenericAlias:
        # Older versions of `typing` don't evaluate these recursively.
        return False
    return all(map(_is_fully_evaluated, typ.__args__))


def _type_param_localns(obj: Any) -> Dict[str, Any]:
    """Namespace mapping PEP 695 type parameter names to their TypeVar objects.

    PEP 695 type parameters (``class Foo[T]: ...`` / ``def f[T](): ...``, Python
    3.12+) live in ``__type_params__``, NOT in module globals. So a stringized
    annotation that references one -- e.g. under ``from __future__ import
    annotations`` -- fails to resolve via `get_type_hints`'s default namespaces
    (``NameError: name 'T' is not defined``). We collect them (from the class's
    full MRO, so inherited generic annotations resolve too) to pass as a local
    namespace. Empty on Python < 3.12, so this is a no-op there."""
    localns: Dict[str, Any] = {}
    classes = obj.__mro__ if inspect.isclass(obj) else (obj,)
    for cls in classes:
        for type_param in getattr(cls, "__type_params__", ()):
            name = getattr(type_param, "__name__", None)
            if name is not None:
                localns.setdefault(name, type_param)
    return localns


def _get_type_hints_backported_syntax(
    obj: Callable[..., Any], include_extras: bool = False
) -> Dict[str, Any]:
    """Same as `typing.get_type_hints()`, but supports new union syntax (X | Y)
    and generics (list[str]) in older versions of Python, and resolves PEP 695
    type parameters in stringized annotations."""

    localns = _type_param_localns(obj)
    try:
        return get_type_hints(
            obj, localns=localns or None, include_extras=include_extras
        )

    except TypeError as e:  # pragma: no cover
        # Resolve new type syntax using eval_type_backport.
        if hasattr(obj, "__annotations__"):
            try:
                from eval_type_backport import eval_type_backport

                # Get global namespace for functions.
                globalns = getattr(obj, "__globals__", None)

                # Get global namespace for classes.
                if globalns is None and hasattr(obj, "__module__"):
                    globalns = sys.modules[getattr(obj, "__module__")].__dict__
                if globalns is None and hasattr(globalns, "__init__"):
                    globalns = getattr(getattr(obj, "__init__"), "__globals__", None)

                out = {
                    k: eval_type_backport(
                        ForwardRef(v), globalns=globalns, localns=localns
                    )
                    for k, v in getattr(obj, "__annotations__").items()
                }
                return out
            except ImportError:
                pass
        raise e


def _check_type(typ: Any, value: Any) -> bool:
    """Check if a value matches a type annotation. To keep runtimes constant, only the
    first element of variable-length collections is checked."""
    # Fast path: exact matches. Named tuples have fields that still need to be checked.
    if type(typ) is type and type(value) is typ and not issubclass(typ, tuple):
        return True

    if is_typing_typealiastype(type(typ)):
        typ = typ.__value__  # type: ignore
    if typ is Any or SubclassableAny in type(value).__bases__:
        return True

    origin = get_origin(typ)
    args = get_args(typ)
    if origin is None:
        origin = typ
    if is_typing_annotated(origin):
        return _check_type(args[0], value)
    if is_typing_union(origin):
        return any(_check_type(arg, value) for arg in args)
    if not isinstance(origin, type):
        if is_typing_literal(origin):
            return any(
                _check_type(arg, value)
                if is_typing_literal(get_origin(arg))
                else type(arg) is type(value) and arg == value
                for arg in args
            )
        if origin is None:
            return value is None
        if isinstance(origin, TypeVar):
            if origin.__bound__ is not None:
                return _check_type(origin.__bound__, value)
            constraints = origin.__constraints__
            return len(constraints) == 0 or any(
                _check_type(c, value) for c in constraints
            )
        if hasattr(origin, "__supertype__"):
            return _check_type(origin.__supertype__, value)
        # Forward references, parameter specifications, etc.
        return True

    # Numeric tower, bytes-like types.
    if origin is float:
        return isinstance(value, (float, int))
    if origin is complex:
        return isinstance(value, (complex, float, int))
    if origin is bytes:
        return isinstance(value, (bytes, bytearray, memoryview))

    # File types. These are never base classes of concrete files.
    if origin is TextIO or (origin is IO and args == (str,)):
        return isinstance(value, io.TextIOBase)
    if origin is BinaryIO or (origin is IO and args == (bytes,)):
        return isinstance(value, (io.RawIOBase, io.BufferedIOBase))
    if origin is IO:
        return isinstance(value, io.IOBase)

    # Structured types.
    if is_typeddict(origin):
        return _check_typeddict(origin, value)
    if getattr(origin, "_is_protocol", False):
        return _check_protocol(origin, value)
    if issubclass(origin, tuple) and origin is not tuple:
        return isinstance(value, origin) and all(
            # NamedTuple annotations can be strings.
            isinstance(annotation, str) or _check_type(annotation, getattr(value, name))
            for name, annotation in getattr(origin, "__annotations__", {}).items()
        )

    # Callables and classes.
    if origin is collections.abc.Callable:
        return callable(value) and (
            len(args) == 0
            or not isinstance(args[0], (list, tuple))
            or _accepts_positional_args(value, len(args[0]))
        )
    if origin is type:
        return _check_class(args[0] if len(args) > 0 else Any, value)

    # Collections.
    if origin is set:
        origin = collections.abc.Set
    if not isinstance(value, origin):
        return False
    if origin is tuple:
        if len(args) == 2 and args[1] is Ellipsis:
            args = args[:1]
        else:
            if args == ((),):  # `Tuple[()]` in older versions of Python.
                args = ()
            # A bare `tuple` can contain anything.
            return typ in (tuple, Tuple) or (
                len(args) == len(value) and all(map(_check_type, args, value))
            )
    if len(args) == 2 and origin in _MAPPING_TYPES:
        return all(
            _check_type(args[0], k) and _check_type(args[1], v)
            for k, v in itertools.islice(value.items(), 1)
        )
    if len(args) == 1 and origin in _COLLECTION_TYPES:
        return all(_check_type(args[0], v) for v in itertools.islice(value, 1))
    return True


_MAPPING_TYPES = (dict, collections.abc.Mapping, collections.abc.MutableMapping)
_COLLECTION_TYPES = (
    tuple,
    list,
    frozenset,
    collections.abc.Set,
    collections.abc.Sequence,
)


def _check_typeddict(typ: Any, value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    try:
        hints = _get_type_hints_backported_syntax(typ, include_extras=True)
    except NameError:
        hints = dict.fromkeys(typ.__annotations__, Any)

    required_keys = set(typ.__required_keys__)
    for key, hint in hints.items():
        # `__required_keys__` can be wrong when annotations are strings.
        while True:
            origin = get_origin(hint)
            if is_typing_required(origin):
                required_keys.add(key)
            elif is_typing_notrequired(origin):
                required_keys.discard(key)
            elif not is_typing_readonly(origin):
                break
            hint = get_args(hint)[0]
        if key in value and not _check_type(hint, value[key]):
            return False
    return required_keys <= value.keys() <= hints.keys()


def _check_protocol(typ: Any, value: Any) -> bool:
    """Check that a value has all of the members of a protocol. We don't check if the
    signatures of methods are compatible."""
    hints = get_type_hints(typ)
    for name in get_protocol_members(typ):
        if (
            name in hints
            and isinstance(value, type)
            and not is_typing_classvar(get_origin(hints[name]))
        ):
            # Classes aren't expected to have instance attributes.
            continue
        if not hasattr(value, name):
            return False
        member = getattr(value, name)
        if name in hints:
            if not _check_type(hints[name], member):
                return False
        elif callable(getattr(typ, name)) and not callable(member):
            return False
    return True


def _check_class(typ: Any, value: Any) -> bool:
    """Check if a value matches `type[typ]`."""
    cls = get_origin(value) or value
    if not isinstance(cls, type):
        return False
    if isinstance(typ, TypeVar):
        typ = typ.__bound__ or Union[typ.__constraints__ or (Any,)]
    if typ is Any:
        return True
    if is_typing_union(get_origin(typ)):
        return any(_check_class(arg, value) for arg in get_args(typ))
    if getattr(typ, "_is_protocol", False):
        return _check_protocol(typ, value)
    return issubclass(cls, get_origin(typ) or typ)


def _accepts_positional_args(func: Callable, num_args: int) -> bool:
    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError):
        # Some builtins don't have signatures.
        return True
    try:
        signature.bind(*range(num_args))
    except TypeError:
        return False
    return True


def is_instance(typ: Any, value: Any) -> bool:
    """Alternative for `isinstance()` that supports type annotations."""

    # Fast path: plain types.
    if type(typ) is type:
        if type(value) is typ:
            return True
        return isinstance_with_fuzzy_numeric_tower(value, typ) is not False

    # Handle Union types.
    # This is common for subcommands: Union[Annotated[Config, ...], Annotated[Config, ...], ...]
    origin = get_origin(typ)
    if origin is Union:
        args = get_args(typ)
        # Recursively check each union member.
        return any(is_instance(arg, value) for arg in args)

    # Handle Annotated types by unwrapping to the base type.
    if origin is Annotated:
        args = get_args(typ)
        if args:
            return is_instance(args[0], value)

    # Handle Literal types.
    if origin is Literal:
        args = get_args(typ)
        return value in args

    try:
        return _check_type(typ, value)
    except TypeError:
        return False
