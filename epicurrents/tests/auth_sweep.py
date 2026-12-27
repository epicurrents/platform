"""Route walker and classifier behind the API authentication sweep, shared by the platform and its projects.

The platform's sweep in :mod:`epicurrents.tests.test_api_auth_sweep` covers every route it can name the helpers of;
a project's routes are swept by the project's own test, which imports these functions and keeps its own allowlist,
because the reasons an endpoint of the project is public, and the helpers that authenticate for it, are the
project's to state. Not a test module, so pytest collects nothing from it.

Accepted shapes, matched against the view function's source:

- A ``_require_*`` helper call — the per-app convention (``_require_auth``, ``_require_staff``,
  ``_require_superuser``, ``_require_federation_auth``, ``_require_access_manager``, …), every
  variant of which resolves the caller before the body runs.
- The share-token pattern — the view handles ``share_token``, raises 401 when neither a session
  nor a token is presented, and routes the object read through the permission layer.
- Delegation to a helper named in the caller's delegate table, whose own source is asserted to
  authenticate.
- An allowlist entry naming the reason the endpoint is public. Adding one is a review decision,
  not a formality — the reason is the contract. Where the route takes a credential of the
  project's own, such as a code or a token, the entry is a :class:`Credential`.

Three further sweeps ask about what a recognised shape does not show: :func:`credentials_unstated`,
:func:`annotation_text_questions` and :func:`logins_open_to_forms`. The last two read the source of
a view and of the functions of its own project that it names. They do not follow a method, a class,
a lambda, a relation such as ``recording.events`` or a model fetched by its name, and they do not
look at the order or the branches a call stands in, so an empty answer is not proof.
"""

import ast
import importlib
import inspect
import re
import textwrap
from collections.abc import Iterator
from dataclasses import dataclass, fields
from functools import partial
from types import FunctionType, ModuleType
from typing import get_args

from django.contrib.auth import alogin, login
from django.urls import get_resolver
from ninja.operation import Operation, PathView
from pydantic import BaseModel

from annotations.models import Annotation, Event, Label
from epicurrents.auth import enforce_session_csrf
from epicurrents.parsers import JSONParser
from epicurrents.permissions import get_read_access_result, get_read_access_results

PERMISSION_MARKERS = (
    "ensure_",
    "can_read_object",
    "can_write_object",
    "can_modify_object",
    "can_annotate_object",
    "get_read_access_result",
)


# A parameter named like this carries a credential; share tokens are the platform's and have a shape of their own.
# The end of the name decides, in snake_case, camelCase or a header's spelling.
CREDENTIAL_NAME = re.compile(
    r"(?:^|[_-]|(?<=[a-z0-9])(?=[A-Z]))(?i:token|code|passcode|secret|key|api_?key|pin|password)$"
)


@dataclass(frozen=True)
class Credential:
    """An allowlist entry for a route that a credential of the project's own opens, each question answered.

    The questions are the ones "the token is the credential" leaves open; see "Credentials of a project's own" in
    docs/agent-rules/cross-cutting-rules.md.
    """

    #: How the value is made and how long it is, and what limits guessing where it is short.
    strength: str
    #: When it stops working by itself.
    expires: str
    #: What it opens, and nothing else.
    opens: str
    #: How somebody ends it early.
    revoked: str


def _iter_mounted() -> Iterator[tuple[str, Operation]]:
    """Yield (url path, Ninja operation) for every mounted operation, deduplicated.

    Ninja's URL callbacks are wrappers closing over a ``PathView``; the operation objects hang
    off it. Walking the resolver rather than importing known ``api`` objects is the point — a
    new mount is swept without anyone registering it.
    """

    def walk(patterns, prefix, out):
        for pattern in patterns:
            if hasattr(pattern, "url_patterns"):
                walk(pattern.url_patterns, prefix + str(pattern.pattern), out)
            else:
                out.append((prefix + str(pattern.pattern), pattern.callback))

    leaves: list = []
    walk(get_resolver().url_patterns, "", leaves)

    seen: set[int] = set()
    for path, callback in leaves:
        for cell in getattr(callback, "__closure__", None) or []:
            candidate = cell.cell_contents
            if isinstance(candidate, PathView):
                for operation in candidate.operations:
                    if id(operation) in seen:
                        continue
                    seen.add(id(operation))
                    yield path, operation


def iter_operations() -> Iterator[tuple[str, list[str], object]]:
    """Yield (url path, methods, view function) for every mounted Ninja operation, deduplicated."""
    for path, operation in _iter_mounted():
        yield path, sorted(operation.methods), operation.view_func


def classify(view_func, delegates: dict[str, tuple[str, ...]]) -> str:
    """Return the auth shape the view's source shows: require / token / delegate / none."""
    source = inspect.getsource(view_func)
    if "_require_" in source:
        return "require"
    if "share_token" in source and "401" in source:
        return "token"
    for delegate in delegates.get(view_func.__module__, ()):
        if delegate in source:
            return "delegate"
    return "none"


def unauthenticated(operations, allowlist: dict, delegates: dict[str, tuple[str, ...]]) -> list[str]:
    """Operations showing no authentication shape and no allowlist entry, as readable lines."""
    violations = []
    for path, methods, view_func in operations:
        key = (view_func.__module__, view_func.__name__)
        if key in allowlist:
            continue
        if classify(view_func, delegates) == "none":
            violations.append(f"{'/'.join(methods)} {path} -> {key[0]}.{key[1]}")
    return violations


def unchecked_share_token_reads(operations, allowlist: dict, delegates: dict[str, tuple[str, ...]]) -> list[str]:
    """Share-token operations whose source never consults the permission layer."""
    violations = []
    for path, methods, view_func in operations:
        if (view_func.__module__, view_func.__name__) in allowlist:
            continue
        if classify(view_func, delegates) != "token":
            continue
        if not any(marker in inspect.getsource(view_func) for marker in PERMISSION_MARKERS):
            violations.append(f"{'/'.join(methods)} {path} -> {view_func.__module__}.{view_func.__name__}")
    return violations


def delegates_that_do_not_authenticate(delegates: dict[str, tuple[str, ...]]) -> list[str]:
    """Delegate helpers whose own source no longer calls a ``_require_*`` helper."""
    broken = []
    for module_name, helpers in delegates.items():
        module = importlib.import_module(module_name)
        for helper_name in helpers:
            if "_require_" not in inspect.getsource(getattr(module, helper_name)):
                broken.append(f"{module_name}.{helper_name}")
    return broken


def stale_allowlist_entries(operations, allowlist: dict) -> list[tuple[str, str]]:
    """Allowlist entries with no mounted operation, so a removal surfaces."""
    live = {(view_func.__module__, view_func.__name__) for _, _, view_func in operations}
    return [key for key in allowlist if key not in live]


def _alias_names(declared) -> Iterator[str]:
    """The other names a field or a parameter goes by, as a header's own name or an alias of a schema's field."""
    for alias in (getattr(declared, "alias", None), getattr(declared, "validation_alias", None)):
        for name in getattr(alias, "choices", [alias]):
            if isinstance(name, str):
                yield name


def _field_names(annotation, seen: set) -> Iterator[str]:
    """The fields of the schemas *annotation* names, nested ones and those inside ``X | None`` or ``list[X]`` too."""
    yield from _alias_names(annotation)
    if inspect.isclass(annotation) and issubclass(annotation, BaseModel) and annotation not in seen:
        seen.add(annotation)
        for name, field in annotation.model_fields.items():
            yield name
            yield from _alias_names(field)
            yield from _field_names(field.annotation, seen)
    for part in get_args(annotation):
        yield from _field_names(part, seen)


def _parameter_names(view_func) -> set[str]:
    """The names a caller fills in: the view's own parameters, and the fields of the schemas among them."""
    names = set()
    namespace = inspect.unwrap(view_func).__globals__
    for name, parameter in inspect.signature(view_func).parameters.items():
        annotation = parameter.annotation
        if isinstance(annotation, str):
            try:
                annotation = eval(annotation, namespace)
            except NameError:
                # Imported for type checking only, so not the type of anything Ninja fills in, such as the request.
                annotation = None
        names.add(name)
        names.update(_alias_names(parameter.default))
        names.update(_field_names(annotation, set()))
    return names


def credentials_unstated(operations, allowlist: dict, *, not_credentials: tuple[str, ...] = ()) -> list[str]:
    """Allowlisted operations that take a credential and whose entry does not say what it is worth.

    A route taking a parameter named like a credential (:data:`CREDENTIAL_NAME`) needs a :class:`Credential` with
    every question answered. *not_credentials* names parameters that only look like one, such as a diagnosis code.
    A route whose credential is checked by a helper named ``_require_*`` needs no allowlist entry and is not asked, so
    a project gives such a helper another name. A credential that the view reads from ``request`` itself, out of a
    header or the query string, is not seen either.
    """
    unstated = []
    for path, methods, view_func in operations:
        entry = allowlist.get((view_func.__module__, view_func.__name__))
        if entry is None:
            continue
        if isinstance(entry, Credential):
            missing = [field.name for field in fields(entry) if not getattr(entry, field.name).strip()]
        else:
            taken = _parameter_names(view_func) - {"share_token", *not_credentials}
            missing = sorted(name for name in taken if CREDENTIAL_NAME.search(name))
        if missing:
            line = f"{'/'.join(methods)} {path} -> {view_func.__module__}.{view_func.__name__}"
            unstated.append(f"{line} ({', '.join(missing)})")
    return unstated


def _owner(module_name: str) -> str:
    """The package that a module's code belongs to: a project, a plugin or an app of the platform.

    The core app counts by its modules, or a view of its would reach the terms through ``can_read_object``.
    """
    parts = module_name.split(".")
    return ".".join(parts[:2] if parts[0] in ("projects", "plugins", "epicurrents") else parts[:1])


def _function_behind(named) -> FunctionType | None:
    """The function that *named* calls, through ``functools.partial`` and decorators; None for a lambda or a class."""
    while isinstance(named, partial):
        named = named.func
    if callable(named) and not inspect.isclass(named):
        named = inspect.unwrap(named)
    return named if isinstance(named, FunctionType) and named.__name__ != "<lambda>" else None


def _named_objects(function) -> Iterator[object]:
    """Every object the source of *function* names, through its module's globals and the imports in its own body."""
    function = inspect.unwrap(function)
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    known = dict(function.__globals__)
    package = known.get("__package__") or function.__module__.rpartition(".")[0]
    for node in ast.walk(tree):
        try:
            if isinstance(node, ast.ImportFrom):
                module = importlib.import_module("." * node.level + (node.module or ""), package)
                for alias in node.names:
                    if not hasattr(module, alias.name):
                        importlib.import_module(f"{module.__name__}.{alias.name}")
                    known[alias.asname or alias.name] = getattr(module, alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    module, top = importlib.import_module(alias.name), alias.name.partition(".")[0]
                    known[alias.asname or top] = module if alias.asname else importlib.import_module(top)
        except (ImportError, RuntimeError):
            # An optional dependency that is not installed, or a model of an app that is not (Django's RuntimeError);
            # the function handles its absence.
            continue

    def resolve(node):
        if isinstance(node, ast.Name):
            return known.get(node.id)
        if isinstance(node, ast.Attribute):
            base = resolve(node.value)
            return getattr(base, node.attr, None) if isinstance(base, ModuleType) else None
        return None

    for node in ast.walk(tree):
        if isinstance(node, (ast.Name, ast.Attribute)):
            named = resolve(node)
            if named is not None:
                yield named


def _reached(view_func) -> list[object]:
    """The objects *view_func* names, and those named by the functions of its own project that it reaches."""
    owner = _owner(view_func.__module__)
    reached: list[object] = []
    waiting, seen = [view_func], {view_func}
    while waiting:
        for named in _named_objects(waiting.pop()):
            reached.append(named)
            function = _function_behind(named)
            if function is not None and _owner(function.__module__) == owner and function not in seen:
                seen.add(function)
                waiting.append(function)
    return reached


def annotation_text_questions(operations, answered: dict) -> list[str]:
    """Operations that reach the annotation models without asking for the caller's read terms.

    Annotation text follows ``apply_middleware``, which only the terms carry: ``can_read_object`` says yes to a
    de-identified reader too. A line is a question rather than a defect, since a view may only write rows, or serve
    none of their text. *answered* maps (module, view name) to the answer.
    """
    questions = []
    for path, methods, view_func in operations:
        if (view_func.__module__, view_func.__name__) in answered:
            continue
        reached = _reached(view_func)
        if any(named is terms for named in reached for terms in (get_read_access_result, get_read_access_results)):
            continue
        models = [model.__name__ for model in (Annotation, Event, Label) if any(named is model for named in reached)]
        if models:
            line = f"{'/'.join(methods)} {path} -> {view_func.__module__}.{view_func.__name__}"
            questions.append(f"{line} reads {', '.join(models)}")
    return questions


def _reads_json_body_only(operation) -> bool:
    """Whether every request the operation answers has a body that a form on another site cannot send.

    An empty body never reaches the parser, so a body the view can do without covers nothing.
    """
    required = any(
        field.is_required()
        for model in operation.models
        if getattr(model, "__ninja_param_source__", None) == "body"
        for field in model.model_fields.values()
    )
    return required and isinstance(operation.api.parser, JSONParser)


def logins_open_to_forms(operations, answered: dict) -> list[str]:
    """Operations that sign a browser in and that a page on another site could submit to.

    The visitor's browser would end up signed in to an account the page chose. A route is covered by a required JSON
    body on an API with :class:`~epicurrents.parsers.JSONParser`, or by ``enforce_session_csrf``. *answered* maps
    (module, view name) to what protects the route instead.
    """
    covered = {(path, op.view_func) for path, op in _iter_mounted() if _reads_json_body_only(op)}
    open_to_forms = []
    for path, methods, view_func in operations:
        if (view_func.__module__, view_func.__name__) in answered or (path, view_func) in covered:
            continue
        reached = _reached(view_func)
        # The check passes a safe method unasked, so it covers no login by GET.
        checked = set(methods) <= {"POST", "PUT", "PATCH", "DELETE"} and any(
            named is enforce_session_csrf for named in reached
        )
        if any(named is login or named is alogin for named in reached) and not checked:
            open_to_forms.append(f"{'/'.join(methods)} {path} -> {view_func.__module__}.{view_func.__name__}")
    return open_to_forms
