"""RESTCONF resource identifiers (RFC 8040 §3.5.3) and the data they name.

``{+restconf}/data/<api-path>``: each step is ``[module-name ":"]
identifier``, qualified at the top level and where the module changes, and
only there (the encoding of RFC 7951 §4, which §3.5.3 follows); a list entry
adds ``=`` and its keys' values, comma-separated and percent-encoded; a
leaf-list entry its value. The path is read from the request as it was sent
(the ASGI ``raw_path``), so a ``%2C`` in a key is a comma of the value and
a ``%2F`` a slash of it, not separators.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote

from tapi213 import yang
from tapi213.errors import RestconfError, not_found
from tapi213.schema import Node, Schema

_JSON_STRING_TYPES = frozenset({
    "string", "enumeration", "identityref", "int64", "uint64", "decimal64",
})


@dataclass(frozen=True)
class Step:
    """One step of a path: a schema node and, for a list or leaf-list
    entry, its key values (canonical, in the order of the node's keys)."""

    node: Node
    keys: tuple[Any, ...] | None = None


@dataclass(frozen=True)
class Target:
    """The resource a data path names. No steps: the datastore."""

    steps: tuple[Step, ...]

    @property
    def node(self) -> Node | None:
        return self.steps[-1].node if self.steps else None

    @property
    def is_datastore(self) -> bool:
        return not self.steps

    @property
    def whole_list(self) -> bool:
        """A list or leaf-list named without an entry's keys: every entry."""
        last = self.steps[-1] if self.steps else None
        return last is not None and last.node.kind in ("list", "leaf-list") and last.keys is None

    def instance_identifier(self) -> str:
        """The target as an RFC 7951 §6.11 instance-identifier, for error-path."""
        out = ""
        parent_module: str | None = None
        for step_ in self.steps:
            node = step_.node
            name = node.qname if node.module != parent_module else node.name
            out += f"/{name}"
            if step_.keys is not None:
                if node.kind == "leaf-list":
                    out += f"[.={yang.quote(str(step_.keys[0]))}]"
                else:
                    out += "".join(
                        f"[{k}={yang.quote(_text(v))}]" for k, v in zip(node.keys, step_.keys, strict=True)
                    )
            parent_module = node.module
        return out or "/"

    def parent(self) -> Target:
        return Target(self.steps[:-1])

    def node_path(self) -> str:
        """The instance-identifier of the target's node, without the last
        step's keys: the path of a list a body's entry is checked under."""
        node = self.node
        assert node is not None
        parent = self.parent()
        prefix = parent.instance_identifier() if parent.steps else ""
        parent_module = parent.node.module if parent.node is not None else None
        return prefix + "/" + (node.qname if node.module != parent_module else node.name)

    def member(self) -> str:
        """The member name of the target in a message body: qualified, as
        every member of a top-level JSON object is (RFC 7951 §4)."""
        assert self.node is not None
        return self.node.qname


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def parse(schema: Schema, api_path: str) -> Target:
    """The target an api-path names (the part after ``{+restconf}/data``,
    still percent-encoded, without the leading ``/``).

    Raises:
        RestconfError: 400 for a path that does not follow §3.5.3 or names a
            node the schema does not have.
    """
    if api_path in ("", "/"):
        return Target(())
    steps: list[Step] = []
    parent = schema.root
    for raw in api_path.strip("/").split("/"):
        if not raw:
            raise RestconfError(400, "invalid-value", "an empty step in the resource path")
        name_part, has_keys, key_part = raw.partition("=")
        name = unquote(name_part)
        node = _resolve(schema, parent, name, Target(tuple(steps)))
        keys: tuple[Any, ...] | None = None
        if has_keys:
            if node.kind == "leaf-list":
                keys = (_key_value(schema, node, node, unquote(key_part), Target(tuple(steps))),)
            elif node.kind == "list":
                values = key_part.split(",")
                if not node.keys:
                    raise RestconfError(
                        400, "invalid-value",
                        f"{node.name} is a list without keys: its entries cannot be named",
                    )
                if len(values) != len(node.keys):
                    raise RestconfError(
                        400, "invalid-value",
                        f"{node.name} has {len(node.keys)} key(s) ({', '.join(node.keys)}); "
                        f"the path gives {len(values)} (RFC 8040 §3.5.3)",
                    )
                keys = tuple(
                    _key_value(schema, node, node.children[f"{node.module}:{k}"], unquote(v), Target(tuple(steps)))
                    for k, v in zip(node.keys, values, strict=True)
                )
            else:
                raise RestconfError(
                    400, "invalid-value", f"{node.name} is a {node.kind}: it takes no key values",
                )
        elif steps and steps[-1].node.kind in ("list", "leaf-list") and steps[-1].keys is None:
            raise RestconfError(
                400, "invalid-value",
                f"{steps[-1].node.name} is a list: a step below it names one of its entries by "
                "its keys (RFC 8040 §3.5.3)",
            )
        steps.append(Step(node, keys))
        parent = node
    return Target(tuple(steps))


def _resolve(schema: Schema, parent: Node, name: str, at: Target) -> Node:
    if parent.kind in ("leaf", "leaf-list"):
        raise RestconfError(
            400, "invalid-value", f"{parent.name} is a {parent.kind}: it has no child {name!r}",
        )
    if ":" in name:
        module = name.split(":", 1)[0]
        if module not in schema.modules or not schema.implemented(module):
            raise RestconfError(
                400, "unknown-namespace", f"{name!r}: module {module!r} is not implemented by this server",
                info={"bad-element": name, "bad-namespace": module},
            )
    node = parent.child(name)
    if node is None:
        meant = parent.namesakes(name)
        raise RestconfError(
            400, "unknown-element",
            f"{name!r} is not a child of {parent.path() if parent.kind != 'root' else 'the datastore'} "
            f"in T-API {schema.release}"
            + (f" (RFC 8040 §3.5.3: a node of another module than its parent's is written "
               f"qualified: {' or '.join(map(repr, meant))})" if meant else ""),
            path=at.instance_identifier(), info={"bad-element": name},
        )
    expected = node.qname if parent.kind == "root" or node.module != parent.module else node.name
    if name != expected:
        raise RestconfError(
            400, "invalid-value",
            f"{name!r} must be written {expected!r} in a resource path (RFC 8040 §3.5.3: the "
            "module name where the module changes, and only there)",
        )
    return node


def _key_value(schema: Schema, list_node: Node, leaf: Node, text: str, at: Target) -> Any:
    """A key's value from the path, as the canonical JSON value of its leaf."""
    base = leaf.type
    while base["b"] == "leafref":
        base = base["target"]
    value: Any = text
    if base["b"] not in _JSON_STRING_TYPES and base["b"] != "union":
        if base["b"] == "boolean":
            value = {"true": True, "false": False}.get(text, text)
        elif base["b"].startswith(("int", "uint")):
            try:
                value = int(text)
            except ValueError:
                value = text
    path = f"{at.instance_identifier().rstrip('/')}/{list_node.name}"
    return yang.leaf_value(schema, leaf.type, value, leaf.module, path)


def encode_key(value: Any) -> str:
    """A key value as it is written in a resource path."""
    return quote(_text(value), safe="")


def location(restconf_root: str, target: Target) -> str:
    """The path of a resource, for a ``Location`` header."""
    out = f"{restconf_root}/data"
    parent_module: str | None = None
    for step_ in target.steps:
        node = step_.node
        out += "/" + (node.qname if node.module != parent_module else node.name)
        if step_.keys is not None:
            out += "=" + ",".join(encode_key(v) for v in step_.keys)
        parent_module = node.module
    return out


# -- finding and changing instances in an RFC 7951 tree --------------------------------


def entry_matches(node: Node, entry: Any, keys: tuple[Any, ...]) -> bool:
    if node.kind == "leaf-list":
        return _text(entry) == _text(keys[0])
    return isinstance(entry, dict) and all(
        _text(entry.get(k)) == _text(v) for k, v in zip(node.keys, keys, strict=True)
    )


def find(tree: dict[str, Any], target: Target) -> Any:
    """The value of the target in ``tree`` (the datastore's members, the
    top-level ``{"tapi-common:context": …}``); raises 404 if it has none.

    A list or leaf-list entry is returned as the entry; a whole list as the
    array of its entries. A non-presence container exists whenever its
    parent does (RFC 7950 §7.5.1): one a body leaves out is empty, not
    missing, and is returned as a new ``{}``.
    """
    current: Any = tree
    parent: Node | None = None
    for index, step_ in enumerate(target.steps):
        node = step_.node
        member = node.qname if parent is None or node.module != parent.module else node.name
        if not isinstance(current, dict):
            raise not_found(_missing(target, index), target.instance_identifier())
        if member not in current:
            if node.kind == "container" and not node.presence:
                current, parent = {}, node
                continue
            raise not_found(_missing(target, index), target.instance_identifier())
        current = current[member]
        if step_.keys is not None:
            match = next((e for e in current if entry_matches(node, e, step_.keys)), None)
            if match is None:
                raise not_found(_missing(target, index), target.instance_identifier())
            current = match
        parent = node
    return current


def _missing(target: Target, index: int) -> str:
    return f"no such resource: {Target(target.steps[: index + 1]).instance_identifier()}"
