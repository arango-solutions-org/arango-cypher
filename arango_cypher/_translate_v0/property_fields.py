"""Read and write each property under the field the mapping stores it in.

A mapping may store a property under another name: ``"title": {"field":
"productName"}``. The query names the property (``i.title``); the document
holds the field. This pass rewrites each property key of a node or
relationship in the parse tree to its field, once, before any site emits it,
the way ``naming`` renames variables, so reads, filters, sorts, inline
pattern maps, CREATE/MERGE maps, ``SET``/``REMOVE`` and the type and index
lookups all see the stored name.

Which entity's mapping applies comes from the semantic pass: the labels (or
relationship types) the query's patterns give the variable. When the query
gives none (``MATCH (n)``, a variable a plan step imports) every entity (or
relationship type) that declares the property is a candidate. The candidates
must agree on its field; when they do not, the query is refused rather than
read under one entity's field for another's documents. A property no
candidate declares keeps its name.

Only values the query shows to be nodes or relationships are renamed. A map
(``UNWIND $rows AS row`` … ``row.title``, ``WITH {title: 1} AS m``) keeps its
keys: its keys are the query's own. A whole node or relationship (``RETURN
n``, ``properties(n)``, ``keys(n)``, ``n['title']``) is the document as
stored, under its fields. A map written whole to a node or relationship
whose mapping renames a property (``SET n += $props``, ``CREATE (n:Item
$props)``) is refused: its keys are property names, and the pass cannot
rename keys it does not see. A map literal there is renamed key by key.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any

from antlr4 import ParserRuleContext
from arango_query_core import CoreError, MappingResolver

from .._antlr.CypherParser import CypherParser
from .naming import _strip_label_backticks
from .semantic_types import NODE, REL, SType

_P = CypherParser


def renamed_properties(resolver: MappingResolver) -> bool:
    """Whether the mapping stores any property under a field of another name."""
    return any(
        info.field != name
        for owner in _all_owners(resolver)
        for name, info in _properties(resolver, owner).items()
    )


def apply_property_fields(
    tree: ParserRuleContext, resolver: MappingResolver, types: dict[ParserRuleContext, SType]
) -> dict[str, str]:
    """Rewrite each node and relationship property key in *tree* to its field.

    *types* is what ``check_semantics`` returned for *tree*. Returns the
    renames made (field -> property name), so a column inferred from a
    property (``RETURN i.title``) keeps the property's name; a field the
    query also names as a property of its own is left out.
    """
    if not renamed_properties(resolver):
        return {}
    renamer = _Renamer(resolver, types)
    for node in _walk(tree):
        renamer.visit(node)
    return {field: name for field, name in renamer.renamed.items() if field not in renamer.kept}


class _Renamer:
    def __init__(self, resolver: MappingResolver, types: dict[ParserRuleContext, SType]) -> None:
        self.resolver = resolver
        self.types = types
        #: field -> property name, for every key this pass renamed.
        self.renamed: dict[str, str] = {}
        #: Keys of nodes and relationships left as written.
        self.kept: set[str] = set()

    def visit(self, node: Any) -> None:
        if isinstance(node, (_P.OC_PropertyOrLabelsExpressionContext, _P.OC_PropertyExpressionContext)):
            lookups = node.oC_PropertyLookup()
            if lookups:
                owner = self._variable_type(node.oC_Atom())
                if owner is not None:
                    self._rename(lookups[0].oC_PropertyKeyName(), owner)
        elif isinstance(node, _P.OC_NodePatternContext):
            self._pattern_map(node.oC_Properties(), self.types.get(node), NODE, node)
        elif isinstance(node, _P.OC_RelationshipDetailContext):
            self._pattern_map(node.oC_Properties(), self.types.get(node), REL, node)
        elif isinstance(node, _P.OC_SetItemContext):
            self._set_item(node)

    def _variable_type(self, atom: CypherParser.OC_AtomContext) -> SType | None:
        """The node or relationship type of *atom* when it is such a variable."""
        if atom.oC_Variable() is None:
            return None
        t = self.types.get(atom)
        return t if t is not None and t.kind in (NODE, REL) else None

    def _pattern_map(
        self, properties: CypherParser.OC_PropertiesContext | None, t: SType | None, kind: str, where: Any
    ) -> None:
        if properties is None:
            return
        owner = t if t is not None and t.kind in (NODE, REL) else SType(kind)
        literal = properties.oC_MapLiteral()
        if literal is not None:
            for key in literal.oC_PropertyKeyName() or []:
                self._rename(key, owner)
            return
        self._refuse_whole_map(owner, where)

    def _set_item(self, item: CypherParser.OC_SetItemContext) -> None:
        """``SET n = {…}`` / ``SET n += {…}``: rename a literal's keys."""
        var, expr = item.oC_Variable(), item.oC_Expression()
        if var is None or expr is None:
            return
        owner = self.types.get(var)
        if owner is None or owner.kind not in (NODE, REL):
            return
        literal = _sole_map_literal(expr)
        if literal is not None:
            for key in literal.oC_PropertyKeyName() or []:
                self._rename(key, owner)
            return
        self._refuse_whole_map(owner, item)

    def _refuse_whole_map(self, owner: SType, where: Any) -> None:
        renamed = sorted(
            f"{name} (stored as {info.field})"
            for label in self._candidates(owner)
            for name, info in _properties(self.resolver, label).items()
            if info.field != name
        )
        if renamed:
            raise CoreError(
                f"`{_text(where)}` writes a map whose keys are not known before it runs, to "
                f"{_describe(owner)} whose mapping stores properties under other names: "
                f"{', '.join(dict.fromkeys(renamed))}. Write each property by name, or as a map literal",
                code="UNSUPPORTED",
            )

    def _rename(self, key_ctx: CypherParser.OC_PropertyKeyNameContext, owner: SType) -> None:
        symbol = _symbol(key_ctx)
        if symbol is None or not symbol.text:
            return
        name = _strip_label_backticks(symbol.text)
        fields = {
            info.field
            for label in self._candidates(owner)
            if (info := _properties(self.resolver, label).get(name)) is not None
        }
        if len(fields) > 1:
            raise CoreError(
                f"Property `{name}` of {_describe(owner)} is stored under different fields "
                f"({', '.join(sorted(fields))}) by the labels it may have; give the variable a label "
                "whose mapping names one field",
                code="UNSUPPORTED",
            )
        field = fields.pop() if fields else name
        if field == name:
            self.kept.add(name)
            return
        _check_field(name, field)
        symbol.text = field
        self.renamed.setdefault(field, name)

    def _candidates(self, owner: SType) -> list[str]:
        """The entities (or relationship types) whose mapping names *owner*'s properties."""
        if owner.labels:
            names: Iterable[str] = owner.labels
        elif owner.kind == REL:
            names = self.resolver.all_relationship_types()
        else:
            names = self.resolver.all_entity_labels()
        out: list[str] = []
        for name in names:
            out.append(name)
            if owner.kind == NODE and self.resolver.is_supertype(name):
                try:
                    out.extend(self.resolver.supertype_members(name))
                except CoreError:
                    pass  # the translator reports the malformed supertype where it resolves it
        return list(dict.fromkeys(out))


def _all_owners(resolver: MappingResolver) -> list[str]:
    return [*resolver.all_entity_labels(), *resolver.all_relationship_types()]


def _properties(resolver: MappingResolver, name: str) -> dict[str, Any]:
    try:
        return resolver.resolve_properties(name)
    except CoreError:
        return {}  # a label the mapping does not know: the translator refuses it where it resolves it


def _check_field(name: str, field: str) -> None:
    """A field reaches the AQL text as a name, so it must be one AQL reads as written.

    The mapping may come from a request, so a field is checked like an escaped
    Cypher name (``naming._reject_unsafe_escaped_names``): a backtick or
    backslash would end AQL's quoting early.
    """
    if not field or "`" in field or "\\" in field:
        raise CoreError(
            f"The mapping stores property `{name}` under field {field!r}, which cannot be passed "
            "safely to AQL: a field must be a non-empty name without backticks or backslashes",
            code="INVALID_MAPPING",
        )


def _sole_map_literal(expr: ParserRuleContext) -> CypherParser.OC_MapLiteralContext | None:
    """The map literal *expr* is, when it is nothing else (``{a: 1}``)."""
    node: Any = expr
    while True:
        if isinstance(node, _P.OC_MapLiteralContext):
            return node
        children = [c for c in (getattr(node, "children", None) or []) if isinstance(c, ParserRuleContext)]
        if len(children) != 1:
            return None
        node = children[0]


def _symbol(ctx: ParserRuleContext) -> Any:
    leaf: Any = ctx
    while getattr(leaf, "children", None) and len(leaf.children) == 1:
        leaf = leaf.children[0]
    return getattr(leaf, "symbol", None)


def _describe(owner: SType) -> str:
    kind = "a relationship" if owner.kind == REL else "a node"
    if owner.labels:
        sep = "|" if owner.kind == REL else ":"
        return f"{kind} :{sep.join(sorted(owner.labels))}"
    return kind


def _text(ctx: ParserRuleContext) -> str:
    text = ctx.getText().strip()
    return text if len(text) <= 80 else text[:80] + "…"


def _walk(tree: Any) -> Iterator[Any]:
    stack = [tree]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(getattr(node, "children", None) or [])
