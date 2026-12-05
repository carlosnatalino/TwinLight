"""The T-API v2.1.3 data-node tree, as ``tools/gen_schema.py`` generated it.

Everything the adapter knows about the YANG comes from here: which members
a node admits, in which module, whether they are configuration, their types,
the identities each identityref accepts and the RPCs' input and output.
Nothing in the adapter spells a member that this tree does not have: the
tests walk every body it serves through :func:`tapi213.yang.check`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any

SCHEMA_FILE = Path(__file__).parent / "schema" / "tapi-v2.1.3.json"

#: The one top-level data node of the implemented modules.
CONTEXT = "tapi-common:context"


@dataclass(eq=False)
class Node:
    """A data node of the schema tree, or an RPC's input or output.

    ``name`` is the local name, ``module`` the module whose namespace the
    node is in (RFC 7950 §7.13: a grouping's nodes take the namespace of the
    module that uses it). ``kind`` is ``container``, ``list``, ``leaf``,
    ``leaf-list``, ``input``, ``output`` or, for the tree's root, ``root``.
    ``config`` is the node's effective ``config`` (None inside an RPC).
    """

    name: str
    module: str
    raw: dict[str, Any]
    schema: Schema
    parent: Node | None = field(default=None, repr=False)

    @property
    def kind(self) -> str:
        return str(self.raw["k"])

    @property
    def qname(self) -> str:
        return f"{self.module}:{self.name}"

    @property
    def config(self) -> bool | None:
        value = self.raw.get("c")
        return None if value is None else bool(value)

    @property
    def type(self) -> dict[str, Any]:
        return dict(self.raw["type"])

    @property
    def keys(self) -> list[str]:
        return list(self.raw.get("keys", []))

    @property
    def min_elements(self) -> int:
        return int(self.raw.get("min", 0))

    @property
    def max_elements(self) -> int | None:
        value = self.raw.get("max")
        return None if value is None else int(value)

    @property
    def mandatory(self) -> bool:
        return bool(self.raw.get("mandatory", False))

    @property
    def presence(self) -> bool:
        return bool(self.raw.get("presence", False))

    @property
    def is_inner(self) -> bool:
        """A node with child data nodes: a container, a list, an RPC part."""
        return self.kind not in ("leaf", "leaf-list")

    @cached_property
    def children(self) -> dict[str, Node]:
        """The child data nodes, keyed by qualified name."""
        out: dict[str, Node] = {}
        for qname, raw in self.raw.get("ch", {}).items():
            module, name = qname.split(":", 1)
            out[qname] = Node(name, module, self.schema.resolve(raw), self.schema, self)
        return out

    def child(self, member: str) -> Node | None:
        """The child a JSON member name names, qualified or simple.

        Only resolves the name; whether its form is the one RFC 7951 §4
        requires is checked by :func:`tapi213.yang.resolve_member`.
        """
        if ":" in member:
            return self.children.get(member)
        if self.kind == "root":
            return None
        return self.children.get(f"{self.module}:{member}")

    def namesakes(self, member: str) -> list[str]:
        """The qualified names of the children whose local name is
        ``member``'s: what a client that got the qualification wrong meant."""
        local = member.split(":", 1)[-1]
        return sorted(q for q, c in self.children.items() if c.name == local and q != member)

    def member(self, child: Node) -> str:
        """The JSON member name of ``child`` under this node (RFC 7951 §4):
        qualified at the top level and where the module changes, simple
        everywhere else."""
        if self.kind == "root" or child.module != self.module:
            return child.qname
        return child.name

    def descend(self, *qnames: str) -> Node:
        """The node at a path of qualified names below this one."""
        node: Node = self
        for qname in qnames:
            found = node.children.get(qname)
            if found is None:
                raise KeyError(f"{node.path()}: no child {qname}")
            node = found
        return node

    def path(self) -> str:
        """The schema node identifier (RFC 7950 §6.5), for messages."""
        parts: list[str] = []
        node: Node | None = self
        while node is not None and node.kind != "root":
            parts.append(node.qname)
            node = node.parent
        return "/" + "/".join(reversed(parts))


class Schema:
    """The generated schema file, with its shared subtrees resolved on use."""

    def __init__(self, document: dict[str, Any]) -> None:
        self.document = document
        self.release: str = document["release"]
        self.modules: dict[str, dict[str, Any]] = document["modules"]
        self.identities: dict[str, list[str]] = document["identities"]
        self._defs: list[dict[str, Any]] = document["defs"]
        self.root = Node(
            "data", "ietf-restconf", {"k": "root", "c": True, "ch": document["data"]}, self,
        )
        self._derived: dict[str, frozenset[str]] = {}

    @classmethod
    def load(cls, path: Path = SCHEMA_FILE) -> Schema:
        return cls(json.loads(path.read_text()))

    def resolve(self, raw: dict[str, Any]) -> dict[str, Any]:
        while "ref" in raw:
            raw = self._defs[int(raw["ref"])]
        return raw

    @property
    def context(self) -> Node:
        return self.root.children[CONTEXT]

    def node(self, *qnames: str) -> Node:
        """The data node at a path of qualified names from the root."""
        return self.root.descend(*qnames)

    def rpc(self, qname: str) -> tuple[Node | None, Node | None]:
        """The input and output of an RPC; None where it has none."""
        rpc = self.document["rpcs"][qname]
        module, _name = qname.split(":", 1)
        parts: list[Node | None] = []
        for part in ("input", "output"):
            raw = rpc[part]
            parts.append(None if raw is None else Node(part, module, self.resolve(raw), self))
        return parts[0], parts[1]

    @property
    def rpc_names(self) -> list[str]:
        return list(self.document["rpcs"])

    def implemented(self, module: str) -> bool:
        info = self.modules.get(module)
        return bool(info and info["implemented"])

    def derived_from(self, identity: str, base: str) -> bool:
        """Whether ``identity`` is derived from ``base``, directly or not
        (RFC 7950 §7.18.2; an identity is not derived from itself)."""
        return identity in self.derived(base)

    def derived(self, base: str) -> frozenset[str]:
        """Every identity derived from ``base``."""
        if base not in self._derived:
            found: set[str] = set()
            frontier = [base]
            while frontier:
                current = frontier.pop()
                for identity, bases in self.identities.items():
                    if current in bases and identity not in found:
                        found.add(identity)
                        frontier.append(identity)
            self._derived[base] = frozenset(found)
        return self._derived[base]


_SCHEMA: Schema | None = None


def schema() -> Schema:
    """The schema, loaded once."""
    global _SCHEMA
    if _SCHEMA is None:
        _SCHEMA = Schema.load()
    return _SCHEMA
