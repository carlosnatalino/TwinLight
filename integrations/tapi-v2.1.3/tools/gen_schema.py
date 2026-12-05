"""Generate the adapter's T-API v2.1.3 schema from the ONF YANG modules.

The adapter checks every request body, every RPC input and every body it
serves against the data-node tree of the T-API v2.1.3 modules it
implements. That tree is generated here, not written by hand, from the
published YANG, with pyang's own parser:

    git clone --depth 1 --branch v2.1.3 \\
        https://github.com/Open-Network-Models-and-Interfaces-ONMI/TAPI /tmp/TAPI
    pip install pyang==2.7.1
    python integrations/tapi-v2.1.3/tools/gen_schema.py /tmp/TAPI/YANG \\
        integrations/tapi-v2.1.3/adapter/tapi213/schema/tapi-v2.1.3.json

pyang resolves what a hand-written table would get wrong: groupings
instantiated in another module's namespace (RFC 7950 §7.13), augments of
data nodes and of RPC input and output (§7.17), typedef chains, ranges,
enumerations, the identities derived from each identityref base, and the
type a leafref points at.

The output is one JSON document:

``modules``
    every module of the release, with its revision, namespace and whether
    the adapter implements it (``implemented``) or only imports it;
``identities``
    every identity, ``"module:NAME"`` → its direct bases;
``data``
    the data tree under the root, keyed ``"module:name"``;
``rpcs``
    each RPC of an implemented module, ``"module:name"`` → its input and
    output trees;
``notifications``
    each notification of an implemented module.

A node is ``{"k": kind, "m": module, "c": config, ...}``: ``kind`` is
``container``, ``list``, ``leaf`` or ``leaf-list``; ``config`` is the
effective ``config`` statement (RFC 7950 §7.21.1), ``null`` inside RPCs and
notifications. Lists carry their ``keys``, ``min``/``max`` elements and
``user`` when ``ordered-by user``; containers ``presence``; leaves a
``type`` and ``mandatory``. Identical subtrees (T-API reuses the same
groupings hundreds of times) are stored once under ``defs`` and referenced
as ``{"ref": n}``.

Only nodes of implemented modules are emitted: a member a client sends
from a module that is only imported is refused with ``unknown-namespace``,
as RFC 7950 §5.6.4 has no data for it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

from pyang import context, repository, statements, types
from pyang.error import err_level, is_error

RELEASE = "v2.1.3"
SOURCE = "https://github.com/Open-Network-Models-and-Interfaces-ONMI/TAPI, tag v2.1.3"

# The modules the adapter serves. The rest of the release is import-only:
# tapi-oam, tapi-streaming and tapi-virtual-network describe functions the
# twin does not have, and tapi-eth, tapi-odu and tapi-dsr are client layers
# above the photonic media layer the twin models.
IMPLEMENTED = (
    "tapi-common",
    "tapi-topology",
    "tapi-connectivity",
    "tapi-path-computation",
    "tapi-photonic-media",
    "tapi-notification",
)

DATA_KINDS = ("container", "list", "leaf", "leaf-list", "choice", "case")


def _load(yang_dir: Path) -> context.Context:
    repo = repository.FileRepository(str(yang_dir), use_env=False)
    ctx = context.Context(repo)
    for path in sorted(yang_dir.glob("tapi-*.yang")):
        ctx.add_module(path.name, path.read_text())
    ctx.validate()
    errors = [
        (pos, tag, args)
        for pos, tag, args in ctx.errors
        if is_error(err_level(tag))
    ]
    if errors:
        for pos, tag, args in errors:
            print(f"{pos}: {tag} {args}", file=sys.stderr)
        raise SystemExit("pyang reported errors; not generating a schema")
    return ctx


def _module_of(stmt: statements.Statement) -> str:
    # The namespace a data node is in: the module whose tree it was placed
    # in by `uses` or `augment`, which pyang records on the expanded copy.
    return str(stmt.i_module.i_modulename)


def _identity_name(stmt: statements.Statement) -> str:
    return f"{stmt.i_module.i_modulename}:{stmt.arg}"


def _type(type_stmt: statements.Statement, leaf: statements.Statement | None) -> dict[str, Any]:
    """The effective type of a leaf: its base type and every restriction."""
    spec = type_stmt.i_type_spec
    ranges: list[list[str]] | None = None
    lengths: list[list[str]] | None = None
    while True:
        if isinstance(spec, types.RangeTypeSpec):
            if ranges is None:
                ranges = [[str(lo), str(hi)] for lo, hi in spec.ranges]
            spec = spec.base
        elif isinstance(spec, types.LengthTypeSpec):
            if lengths is None:
                lengths = [[str(lo), str(hi)] for lo, hi in spec.lengths]
            spec = spec.base
        elif isinstance(spec, types.PatternTypeSpec):
            raise SystemExit(f"{type_stmt.pos}: patterns are not handled; none in {RELEASE}")
        else:
            break
    out: dict[str, Any]
    if isinstance(spec, types.IntTypeSpec):
        out = {"b": spec.name}
    elif isinstance(spec, types.Decimal64TypeSpec):
        out = {"b": "decimal64", "fd": spec.fraction_digits}
    elif isinstance(spec, types.BooleanTypeSpec):
        out = {"b": "boolean"}
    elif isinstance(spec, types.EmptyTypeSpec):
        out = {"b": "empty"}
    elif isinstance(spec, types.StringTypeSpec):
        out = {"b": "string"}
    elif isinstance(spec, (types.EnumTypeSpec, types.EnumerationTypeSpec)):
        out = {"b": "enumeration", "enums": [name for name, _ in spec.enums]}
    elif isinstance(spec, types.IdentityrefTypeSpec):
        out = {"b": "identityref", "bases": [_identity_name(b.i_identity) for b in spec.idbases]}
    elif isinstance(spec, (types.PathTypeSpec, types.LeafrefTypeSpec)):
        target = getattr(leaf, "i_leafref_ptr", None) if leaf is not None else None
        if not target:
            raise SystemExit(f"{type_stmt.pos}: leafref without a resolved target")
        node = target[0]
        out = {
            "b": "leafref",
            "path": type_stmt.search_one("path").arg,
            "target": _type(node.search_one("type"), node),
        }
    elif isinstance(spec, types.UnionTypeSpec):
        out = {"b": "union", "types": [_type(t, leaf) for t in spec.types]}
    else:
        raise SystemExit(f"{type_stmt.pos}: unhandled type {type(spec).__name__}")
    if ranges is not None:
        out["range"] = ranges
    if lengths is not None:
        out["length"] = lengths
    # The typedef the leaf names, for error messages and documentation.
    name = type_stmt.arg
    if ":" not in name and getattr(type_stmt, "i_typedef", None) is not None:
        name = f"{type_stmt.i_typedef.i_module.i_modulename}:{name}"
    out["name"] = name
    return out


class Builder:
    def __init__(self) -> None:
        self.defs: list[Any] = []
        self._index: dict[str, int] = {}

    def intern(self, node: dict[str, Any]) -> dict[str, Any]:
        """Store a container or list body once; return a reference to it."""
        text = json.dumps(node, sort_keys=True)
        if len(text) < 200:
            return node
        digest = hashlib.sha1(text.encode()).hexdigest()
        if digest not in self._index:
            self._index[digest] = len(self.defs)
            self.defs.append(node)
        return {"ref": self._index[digest]}

    def children(self, stmt: statements.Statement) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for child in getattr(stmt, "i_children", []):
            if child.keyword not in DATA_KINDS:
                continue
            if _module_of(child) not in IMPLEMENTED:
                continue
            if child.keyword in ("choice", "case"):
                # Choices are transparent in RFC 7951; none occurs in the
                # implemented modules of this release, so none is modelled.
                raise SystemExit(f"{child.pos}: choice/case not handled")
            out[f"{_module_of(child)}:{child.arg}"] = self.node(child)
        return out

    def node(self, stmt: statements.Statement) -> dict[str, Any]:
        kind = stmt.keyword
        config = getattr(stmt, "i_config", None)
        node: dict[str, Any] = {"k": kind, "m": _module_of(stmt), "c": config}
        if kind in ("leaf", "leaf-list"):
            node["type"] = _type(stmt.search_one("type"), stmt)
            mandatory = stmt.search_one("mandatory")
            if kind == "leaf" and mandatory is not None and mandatory.arg == "true":
                node["mandatory"] = True
            if kind == "leaf" and stmt.parent.keyword == "list":
                keys = [k.arg for k in getattr(stmt.parent, "i_key", []) or []]
                if stmt.arg in keys:
                    node["key"] = True
        if kind in ("list", "leaf-list"):
            for limit, name in (("min-elements", "min"), ("max-elements", "max")):
                found = stmt.search_one(limit)
                if found is not None and found.arg != "unbounded":
                    node[name] = int(found.arg)
            ordered = stmt.search_one("ordered-by")
            if ordered is not None and ordered.arg == "user":
                node["user"] = True
        if kind == "list":
            node["keys"] = [k.arg for k in getattr(stmt, "i_key", []) or []]
        if kind == "container" and stmt.search_one("presence") is not None:
            node["presence"] = True
        if kind in ("container", "list", "input", "output", "notification"):
            node["ch"] = self.children(stmt)
            return self.intern(node)
        return node


def generate(yang_dir: Path) -> dict[str, Any]:
    ctx = _load(yang_dir)
    modules: dict[str, Any] = {}
    identities: dict[str, list[str]] = {}
    for (name, _rev), module in sorted(ctx.modules.items()):
        if not name.startswith("tapi-"):
            continue
        revision = module.search_one("revision")
        modules[name] = {
            "revision": revision.arg if revision is not None else None,
            "namespace": module.search_one("namespace").arg,
            "prefix": module.search_one("prefix").arg,
            "implemented": name in IMPLEMENTED,
        }
        for identity in module.i_identities.values():
            identities[_identity_name(identity)] = sorted(
                _identity_name(base.i_identity) for base in identity.search("base")
            )

    builder = Builder()
    data: dict[str, Any] = {}
    rpcs: dict[str, Any] = {}
    notifications: dict[str, Any] = {}
    for name in IMPLEMENTED:
        module = ctx.get_module(name)
        for stmt in module.i_children:
            qualified = f"{name}:{stmt.arg}"
            if stmt.keyword in ("container", "list", "leaf", "leaf-list"):
                data[qualified] = builder.node(stmt)
            elif stmt.keyword == "rpc":
                rpc: dict[str, Any] = {}
                for part in ("input", "output"):
                    found = stmt.search_one(part)
                    if found is None:
                        found = next((c for c in stmt.i_children if c.keyword == part), None)
                    rpc[part] = (
                        builder.intern({"k": part, "m": name, "c": None, "ch": builder.children(found)})
                        if found is not None and builder.children(found)
                        else None
                    )
                rpcs[qualified] = rpc
            elif stmt.keyword == "notification":
                notifications[qualified] = builder.intern(
                    {"k": "notification", "m": name, "c": None, "ch": builder.children(stmt)}
                )
    return {
        "release": RELEASE,
        "generator": "integrations/tapi-v2.1.3/tools/gen_schema.py",
        # Derived from ONF's T-API YANG modules, which ONF publishes under the
        # Apache License 2.0.
        "source": SOURCE,
        "license": "Apache-2.0 (ONF T-API YANG modules)",
        "modules": modules,
        "identities": dict(sorted(identities.items())),
        "data": data,
        "rpcs": dict(sorted(rpcs.items())),
        "notifications": notifications,
        "defs": builder.defs,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("yang_dir", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    schema = generate(args.yang_dir)
    args.output.write_text(json.dumps(schema, separators=(",", ":"), sort_keys=False) + "\n")
    print(
        f"{args.output}: {len(schema['data'])} top-level nodes, {len(schema['rpcs'])} RPCs, "
        f"{len(schema['identities'])} identities, {len(schema['defs'])} shared subtrees, "
        f"{args.output.stat().st_size // 1024} KiB"
    )


if __name__ == "__main__":
    main()
