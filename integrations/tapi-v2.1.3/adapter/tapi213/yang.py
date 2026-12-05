"""YANG data in JSON (RFC 7951), checked against the T-API v2.1.3 schema.

:func:`check` is the one place a JSON value meets the schema. It refuses a
body that does not follow the encoding and returns the value in canonical
form, so two encodings of the same data compare equal:

- a member name is qualified with its module at the top level and wherever
  the module changes, and in simple form everywhere else (§4). The other
  form is a malformed message, a module the server does not implement an
  unknown namespace, a name the node does not have an unknown element;
- a list is an array of objects, each with its keys (§5.4); a leaf-list an
  array (§5.3); ``empty`` is ``[null]`` (§6.9);
- int8 to uint32 are JSON numbers; int64, uint64 and decimal64 are JSON
  strings in YANG's lexical form (§6.1), returned canonical (RFC 7950 §9.2.2,
  §9.3.2); an identityref is qualified when its module is not the leaf's
  (§6.8), and is returned qualified always.

What a value means to the twin is decided elsewhere. Which nodes a mode
admits is decided here:

``edit``
    the body of a configuration edit. ``config false`` members are
    validated and then dropped: they are state the server reports, so a
    body read with ``content=all`` and sent back is accepted, as the twin
    accepts it.
``input``
    an RPC's input.
``data``
    a body the adapter serves; the tests check every one in this mode.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any

from tapi213.errors import RestconfError
from tapi213.schema import Node, Schema

_INT_BOUNDS = {
    "int8": (-(2**7), 2**7 - 1),
    "int16": (-(2**15), 2**15 - 1),
    "int32": (-(2**31), 2**31 - 1),
    "int64": (-(2**63), 2**63 - 1),
    "uint8": (0, 2**8 - 1),
    "uint16": (0, 2**16 - 1),
    "uint32": (0, 2**32 - 1),
    "uint64": (0, 2**64 - 1),
}
_STRING_INTS = frozenset({"int64", "uint64"})
_INTEGER = re.compile(r"[+-]?[0-9]+")
_DECIMAL = re.compile(r"[+-]?[0-9]+(\.[0-9]+)?")
_DECIMAL64_BOUND = Decimal(2**63)
_IDENTIFIER = r"[A-Za-z_][A-Za-z0-9_.-]*"
_MEMBER_NAME = re.compile(rf"(?:{_IDENTIFIER}:)?{_IDENTIFIER}")

MODES = ("edit", "input", "data")


# -- instance-identifiers (RFC 7951 §6.11), for error-path -------------------
#
# A path is built as a body is walked: each member name is already in the
# form RFC 7951 §6.11 gives an instance-identifier's steps (qualified where
# the module changes), and a list entry adds its key predicates, or its
# position when it has no keys (RFC 7950 §9.13.2).


def quote(value: str) -> str:
    """A predicate value in XPath quotes (RFC 7950 §9.13)."""
    return f"'{value}'" if "'" not in value else f'"{value}"'


def predicates(node: Node, entry: dict[str, Any]) -> str:
    """The key predicates of a list entry: ``[uuid='…']``."""
    return "".join(f"[{k}={quote(_text(entry[k]))}]" for k in node.keys)


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


# -- leaf values --------------------------------------------------------------


def _bad_element(path: str, message: str) -> RestconfError:
    """A value of the wrong JSON type: RFC 6241's ``bad-element``."""
    return RestconfError(
        400, "bad-element", message, path=path, info={"bad-element": path.rsplit("/", 1)[-1]},
    )


def _invalid(path: str, message: str, app_tag: str | None = None) -> RestconfError:
    return RestconfError(400, "invalid-value", message, path=path, app_tag=app_tag)


def canonical_decimal(value: Decimal, fraction_digits: int) -> str:
    """RFC 7950 §9.3.2: no ``+``, a decimal point, no leading or trailing
    zeros beyond the one digit each side needs."""
    text = f"{value:f}"
    if "." not in text:
        text += ".0"
    whole, frac = text.split(".")
    frac = frac.rstrip("0") or "0"
    if whole in ("-0", "+0"):
        whole = "0" if frac == "0" else whole.replace("+", "")
    return f"{whole}.{frac}"


def _in_ranges(value: Decimal | int, ranges: list[list[str]], parse: Any) -> bool:
    for lo, hi in ranges:
        low = None if lo == "min" else parse(lo)
        high = None if hi == "max" else parse(hi)
        if (low is None or value >= low) and (high is None or value <= high):
            return True
    return False


def leaf_value(schema: Schema, type_: dict[str, Any], value: Any, module: str, path: str) -> Any:
    """The canonical value of a leaf or leaf-list entry of ``type_``.

    ``module`` is the leaf's module, against which an identityref in simple
    form resolves.
    """
    base = type_["b"]
    name = type_.get("name", base)
    if base in _INT_BOUNDS:
        lo, hi = _INT_BOUNDS[base]
        if base in _STRING_INTS:
            if not isinstance(value, str):
                raise _bad_element(
                    path, f"{name} is a JSON string in RFC 7951 §6.1, not {_json_type(value)}",
                )
            if not _INTEGER.fullmatch(value):
                raise _invalid(path, f"{value!r} is not a {name} (RFC 7950 §9.2.1)")
            number = int(value)
        else:
            if isinstance(value, bool) or not isinstance(value, int):
                raise _bad_element(
                    path, f"{name} is a JSON number in RFC 7951 §6.1, not {_json_type(value)}",
                )
            number = value
        if not lo <= number <= hi:
            raise _invalid(path, f"{number} is out of the range of {base}")
        if "range" in type_ and not _in_ranges(number, type_["range"], int):
            raise _invalid(path, f"{number} is out of the range of {name}")
        return str(number) if base in _STRING_INTS else number
    if base == "decimal64":
        if not isinstance(value, str):
            raise _bad_element(
                path, f"decimal64 is a JSON string in RFC 7951 §6.1, not {_json_type(value)}",
            )
        if not _DECIMAL.fullmatch(value):
            raise _invalid(path, f"{value!r} is not a decimal64 (RFC 7950 §9.3.1)")
        digits = int(type_["fd"])
        frac = value.split(".", 1)[1] if "." in value else ""
        if len(frac) > digits:
            raise _invalid(path, f"{value!r} has more than the {digits} fraction digits of {name}")
        try:
            decimal = Decimal(value)
        except InvalidOperation as exc:  # pragma: no cover - the pattern admits only numbers
            raise _invalid(path, f"{value!r} is not a decimal64") from exc
        if abs(decimal) * (Decimal(10) ** digits) >= _DECIMAL64_BOUND:
            raise _invalid(path, f"{value!r} is out of the range of a decimal64 with {digits} digits")
        if "range" in type_ and not _in_ranges(decimal, type_["range"], Decimal):
            raise _invalid(path, f"{value!r} is out of the range of {name}")
        return canonical_decimal(decimal, digits)
    if base == "boolean":
        if not isinstance(value, bool):
            raise _bad_element(path, f"a boolean is JSON true or false, not {_json_type(value)}")
        return value
    if base == "empty":
        if value != [None]:
            raise _bad_element(path, "an empty leaf is [null] in RFC 7951 §6.9")
        return [None]
    if base == "string":
        if not isinstance(value, str):
            raise _bad_element(path, f"a string, not {_json_type(value)}")
        if "length" in type_ and not _in_ranges(len(value), type_["length"], int):
            raise _invalid(path, f"the length of {value!r} is out of the range of {name}")
        return value
    if base == "enumeration":
        if not isinstance(value, str):
            raise _bad_element(path, f"an enumeration is a JSON string, not {_json_type(value)}")
        if value not in type_["enums"]:
            raise _invalid(
                path, f"{value!r} is not a value of {name}: {', '.join(type_['enums'])}",
            )
        return value
    if base == "identityref":
        return _identityref(schema, type_, value, module, path)
    if base == "leafref":
        return leaf_value(schema, type_["target"], value, module, path)
    if base == "union":
        for member in type_["types"]:
            try:
                return leaf_value(schema, member, value, module, path)
            except RestconfError:
                continue
        raise _invalid(path, f"{value!r} is not a value of any type of the union {name}")
    raise AssertionError(f"unhandled YANG type {base}")  # pragma: no cover


def _identityref(schema: Schema, type_: dict[str, Any], value: Any, module: str, path: str) -> str:
    name = type_.get("name", "identityref")
    if not isinstance(value, str):
        raise _bad_element(path, f"an identityref is a JSON string, not {_json_type(value)}")
    if ":" in value:
        prefix, _ident = value.split(":", 1)
        if prefix not in schema.modules:
            raise RestconfError(
                400, "unknown-namespace", f"{value!r}: no module {prefix!r} in this server",
                path=path, info={"bad-namespace": prefix},
            )
        qualified = value
    else:
        qualified = f"{module}:{value}"
    if qualified not in schema.identities:
        if ":" not in value:
            others = sorted(i for i in schema.identities if i.endswith(f":{value}"))
            if others:
                # The simple form names an identity of the leaf's own module,
                # which has none of that name: a wrong value, with a hint.
                raise _invalid(
                    path,
                    f"{value!r} is not an identity of {module}; RFC 7951 §6.8 writes an "
                    f"identity of another module qualified: {' or '.join(others)}",
                )
        raise _invalid(path, f"{value!r} is not an identity")
    bases = type_["bases"]
    if not all(schema.derived_from(qualified, base) for base in bases):
        allowed = sorted(set.intersection(*(set(schema.derived(b)) for b in bases)))
        raise _invalid(
            path,
            f"{value!r} is not derived from {' and '.join(bases)} ({name}); one of: "
            + ", ".join(allowed),
        )
    return qualified


def _json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "a string"
    if isinstance(value, list):
        return "an array"
    return "an object"


# -- trees --------------------------------------------------------------------


def check(schema: Schema, node: Node, value: Any, mode: str, path: str) -> Any:
    """The canonical value of ``node``'s member, whose JSON value is ``value``.

    ``path`` is the instance-identifier of the member, for error-path. For a
    list it is the list's own path; entries add their keys.
    """
    if node.kind in ("container", "input", "output"):
        if not isinstance(value, dict):
            raise _bad_element(path, f"{node.name} is a container: a JSON object, not {_json_type(value)}")
        return members(schema, node, value, mode, path)
    if node.kind == "list":
        if not isinstance(value, list):
            raise _bad_element(
                path, f"{node.name} is a list: a JSON array of entries (RFC 7951 §5.4), "
                f"not {_json_type(value)}",
            )
        out = []
        seen: set[tuple[Any, ...]] = set()
        for index, entry in enumerate(value):
            entry_path = _entry_path(path, node, entry, index)
            if not isinstance(entry, dict):
                raise _bad_element(entry_path, f"an entry of {node.name} is a JSON object")
            checked = members(schema, node, entry, mode, entry_path)
            if node.keys:
                # The keys as sent: an edit drops a state list's members once
                # checked, keys included, and the list with them.
                missing = [k for k in node.keys if k not in entry]
                if missing:
                    raise RestconfError(
                        400, "missing-element",
                        f"an entry of {node.name} has no key {missing[0]!r}", path=entry_path,
                        info={"bad-element": missing[0]},
                    )
                key = tuple(_text(checked.get(k, entry[k])) for k in node.keys)
                if key in seen:
                    raise _invalid(
                        entry_path, f"two entries of {node.name} have the same key", "data-not-unique",
                    )
                seen.add(key)
            out.append(checked)
        return out
    if node.kind == "leaf-list":
        if not isinstance(value, list):
            raise _bad_element(
                path, f"{node.name} is a leaf-list: a JSON array (RFC 7951 §5.3), "
                f"not {_json_type(value)}",
            )
        values = [
            leaf_value(schema, node.type, item, node.module, f"{path}[.={quote(_text(item))}]")
            for item in value
        ]
        if node.config and len(set(map(_text, values))) != len(values):
            raise _invalid(path, f"the values of the configuration leaf-list {node.name} must be unique")
        return values
    return leaf_value(schema, node.type, value, node.module, path)


def _entry_path(path: str, node: Node, entry: Any, index: int) -> str:
    keys = node.keys
    if keys and isinstance(entry, dict):
        simple = {k: entry.get(k) for k in keys}
        if all(v is not None for v in simple.values()):
            return path + "".join(f"[{k}={quote(_text(v))}]" for k, v in simple.items())
    return f"{path}[{index + 1}]"


def members(
    schema: Schema, parent: Node, obj: dict[str, Any], mode: str, path: str, *, top: bool = False,
) -> dict[str, Any]:
    """The canonical members of a JSON object whose schema node is ``parent``.

    ``top``: the object is a message body, whose members RFC 7951 §4
    qualifies whatever their parent ("all members of a top-level JSON
    object").
    """
    out: dict[str, Any] = {}
    for member, value in obj.items():
        child = resolve_member(schema, parent, member, path, top=top)
        # The instance-identifier's step, which is simple where a top-level
        # member name is qualified.
        member_path = f"{path}/{parent.member(child)}"
        checked = check(schema, child, value, mode, member_path)
        if mode == "edit" and child.config is False:
            continue
        out[member] = checked
    return out


def resolve_member(
    schema: Schema, parent: Node, member: str, path: str, *, top: bool = False,
) -> Node:
    """The schema node a member name names under ``parent``, or the 400 a
    name that names none earns (see the module docstring)."""
    if not _MEMBER_NAME.fullmatch(member):
        raise RestconfError(
            400, "unknown-element",
            f"{member!r} is not a member name (RFC 7951 §4: [module-name ':'] identifier)",
            path=path or "/", info={"bad-element": member},
        )
    if ":" in member:
        module = member.split(":", 1)[0]
        if module not in schema.modules or not schema.implemented(module):
            raise RestconfError(
                400, "unknown-namespace",
                f"{member!r}: module {module!r} is not implemented by this server"
                + ("" if module not in schema.modules else
                   " (it is only imported: RFC 7950 §5.6.4 gives it no data nodes)"),
                path=path or "/", info={"bad-element": member, "bad-namespace": module},
            )
    child = parent.child(member)
    if child is None:
        where = parent.path() if parent.kind != "root" else "the datastore"
        meant = parent.namesakes(member)
        raise RestconfError(
            400, "unknown-element",
            f"{member!r} is not a member of {where} in T-API {schema.release}"
            + (f" (RFC 7951 §4: a member of another module than its parent's is "
               f"qualified: {' or '.join(map(repr, meant))})" if meant else ""),
            path=path or "/", info={"bad-element": member},
        )
    expected = child.qname if top else parent.member(child)
    if member != expected:
        raise RestconfError(
            400, "malformed-message",
            f"{member!r} must be written {expected!r}: RFC 7951 §4 qualifies a member "
            "name at the top level and where the module changes, and only there",
            path=path or "/",
        )
    return child


# -- constraints on a whole tree (RFC 7950 §8.3.3, §7.7.5, §7.8.6) ------------


def _constraint(path: str, app_tag: str, message: str) -> RestconfError:
    """RFC 7950 §15.2, §15.3: a list with too many or too few entries is
    ``operation-failed`` with the app-tag naming which. RFC 8040 §7 pairs
    that tag with 412 or 500, neither of which says the request is at fault;
    the adapter answers 400, the status of every other error in a request's
    data."""
    return RestconfError(400, "operation-failed", message, path=path, app_tag=app_tag)



def constraints(node: Node, value: Any, path: str, *, config_only: bool) -> None:
    """Refuse a tree that breaks a ``min-elements``, ``max-elements`` or
    ``mandatory`` constraint (RFC 7950 §8 validation, on the datastore's
    configuration after an edit, or on an RPC's input).

    With ``config_only`` only configuration nodes are checked: the state of
    a list is not the client's to satisfy.
    """
    if node.kind not in ("container", "input", "output", "list"):
        return
    entries = value if node.kind == "list" else [value]
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        entry_path = _entry_path(path, node, entry, index) if node.kind == "list" else path
        for child in node.children.values():
            if config_only and child.config is False:
                continue
            member = node.member(child)
            present = entry.get(member)
            child_path = f"{entry_path}/{member}"
            if child.kind in ("list", "leaf-list"):
                count = len(present) if isinstance(present, list) else 0
                if count < child.min_elements:
                    raise _constraint(
                        child_path, "too-few-elements",
                        f"{child.name} needs at least {child.min_elements} "
                        f"entr{'y' if child.min_elements == 1 else 'ies'}, has {count}",
                    )
                if child.max_elements is not None and count > child.max_elements:
                    raise _constraint(
                        child_path, "too-many-elements",
                        f"{child.name} admits at most {child.max_elements} entries, has {count}",
                    )
            elif child.kind == "leaf" and child.mandatory and present is None:
                raise RestconfError(
                    400, "missing-element", f"{child.name} is mandatory", path=child_path,
                    info={"bad-element": child.name},
                )
            if present is not None and child.kind in ("container", "list"):
                # RFC 7950 §7.6.5: a non-presence container that is absent
                # imposes nothing below it; nor does an absent list.
                constraints(child, present, child_path, config_only=config_only)


# -- content=config / nonconfig (RFC 8040 §4.8.1) -----------------------------


def filter_content(node: Node, value: Any, content: str) -> Any:
    """The part of ``node``'s value that ``content`` selects, or None when
    nothing of it is selected.

    ``config``: configuration nodes only. ``nonconfig``: ``config false``
    nodes with the configuration ancestors that hold them and the keys of
    each list entry on the way (RFC 8040 Appendix B.3.1, Example 3).
    """
    if content == "all":
        return value
    if node.kind in ("leaf", "leaf-list"):
        return value if (node.config is not False) == (content == "config") else None
    if node.config is False:
        return value if content == "nonconfig" else None
    if node.kind == "list":
        out = []
        for entry in value:
            kept = _filter_object(node, entry, content)
            if kept is not None:
                out.append(kept)
        return out or None
    return _filter_object(node, value, content)


def _filter_object(node: Node, obj: dict[str, Any], content: str) -> dict[str, Any] | None:
    out: dict[str, Any] = {}
    selected = False
    for member, value in obj.items():
        child = node.child(member)
        if child is None:  # pragma: no cover - served bodies are checked
            continue
        if node.kind == "list" and child.name in node.keys and child.module == node.module:
            out[member] = value
            continue
        kept = filter_content(child, value, content)
        if kept is not None:
            out[member] = kept
            selected = True
    if node.kind == "list":
        # An entry of a configuration list is configuration, keys and all.
        return out if (content == "config" or selected) else None
    return out if (selected or (content == "config" and node.presence)) else None


def normalize(node: Node, value: Any) -> Any:
    """``value`` with every list's entries and leaf-list's values in one
    order (their keys', their values'), for comparing configurations: none
    of the implemented modules orders a list ``by user``."""
    if node.kind in ("container", "input", "output"):
        if not isinstance(value, dict):
            return value
        out = {}
        for member, item in value.items():
            child = node.child(member)
            out[member] = item if child is None else normalize(child, item)
        return out
    if node.kind == "list" and isinstance(value, list):
        entries = [normalize_entry(node, e) for e in value]
        return sorted(entries, key=lambda e: json.dumps(
            [e.get(k) for k in node.keys] if node.keys and isinstance(e, dict) else e, sort_keys=True,
        ))
    if node.kind == "leaf-list" and isinstance(value, list):
        return sorted(value, key=_text)
    return value


def normalize_entry(node: Node, entry: Any) -> Any:
    if not isinstance(entry, dict):
        return entry
    out = {}
    for member, item in entry.items():
        child = node.child(member)
        out[member] = item if child is None else normalize(child, item)
    return out
