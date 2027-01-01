"""The field service data: test data for text, geospatial and vector search.

``tests/fixtures/field_service/data.json`` holds each record once. From it this
module derives everything a test needs, so that no copy can disagree:

* :func:`documents` and :func:`edges`, for either ArangoDB layout
  (:data:`COLLECTIONS`, one collection per label, or :data:`LABELLED`, one
  collection for every label);
* :func:`mapping`, the mapping of that layout;
* :func:`questions`, with the answers they should have.

:func:`load` puts a layout in an empty database, with its indexes.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from arango_query_core import MappingBundle

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "field_service"

ANALYZER = "text_en"
DIMENSIONS = 8

#: Relationship -> the ticket field that names its target, and the target's label.
RELATIONSHIPS = {"atSite": ("site", "Site"), "raisedBy": ("customer", "Customer")}
#: What a label's records hold beside their key, as Cypher sees it.
PROPERTIES = {
    "Site": ("name", "location"),
    "Customer": ("name",),
    "Ticket": ("body", "status"),
    "Note": ("body",),
}


@dataclass(frozen=True)
class FieldService:
    """The records by label, as ``data.json`` writes them."""

    records: Mapping[str, list[dict[str, Any]]]
    query_embeddings: Mapping[str, list[float]]

    def record(self, key: str) -> dict[str, Any]:
        return next(r for rows in self.records.values() for r in rows if r["key"] == key)


@dataclass(frozen=True)
class Layout:
    """Where each label and relationship is stored."""

    name: str
    labelled: bool
    """Several labels share a collection, told apart by ``kind``."""
    labels: Mapping[str, str]
    relationships: Mapping[str, str]

    @property
    def view(self) -> str:
        return f"field_service_{self.name}_text"

    def __str__(self) -> str:
        return self.name


COLLECTIONS = Layout(
    "collections",
    False,
    {"Site": "sites", "Customer": "customers", "Ticket": "tickets", "Note": "notes"},
    {"atSite": "at_site", "raisedBy": "raised_by"},
)
LABELLED = Layout(
    "labelled",
    True,
    dict.fromkeys(PROPERTIES, "vertices"),
    dict.fromkeys(RELATIONSHIPS, "edges"),
)
LAYOUTS = (COLLECTIONS, LABELLED)


@dataclass(frozen=True)
class Question:
    id: str
    question: str
    cypher: str
    needs: frozenset[str]
    params: Mapping[str, Any]
    answer: tuple[str, ...] | None = None
    ordered: bool = False
    undecided: frozenset[str] = frozenset()
    counts: Mapping[str, int] | None = None
    refused: str | None = None
    waits_for: str | None = None


def field_service() -> FieldService:
    data = json.loads((FIXTURE_DIR / "data.json").read_text(encoding="utf-8"))
    return FieldService(
        records={
            "Site": data["sites"],
            "Customer": data["customers"],
            "Ticket": data["tickets"],
            "Note": data["notes"],
        },
        query_embeddings=data["query_embeddings"],
    )


def questions() -> list[Question]:
    """Every question, its parameters filled in from the file's ``values`` and
    the data's ``query_embeddings``."""
    raw = yaml.safe_load((FIXTURE_DIR / "questions.yml").read_text(encoding="utf-8"))
    values = {**raw["values"], **field_service().query_embeddings}
    return [
        Question(
            id=q["id"],
            question=q["question"],
            cypher=q["cypher"],
            needs=frozenset(q["needs"]),
            params={name: values[value] for name, value in q.get("params", {}).items()},
            answer=tuple(q["answer"]) if "answer" in q else None,
            ordered=q.get("ordered", False),
            undecided=frozenset(q.get("undecided", ())),
            counts=q.get("counts"),
            refused=q.get("refused"),
            waits_for=q.get("waits_for"),
        )
        for q in raw["questions"]
    ]


# ---------------------------------------------------------------------------
# As ArangoDB documents
# ---------------------------------------------------------------------------


def documents(data: FieldService, layout: Layout) -> dict[str, list[dict[str, Any]]]:
    """The documents of each collection."""
    out: dict[str, list[dict[str, Any]]] = {name: [] for name in layout.labels.values()}
    foreign_keys = {source for source, _ in RELATIONSHIPS.values()}
    for label, records in data.records.items():
        for record in records:
            doc = {"_key": record["key"]}
            if layout.labelled:
                doc["kind"] = label
            doc.update({k: v for k, v in record.items() if k != "key" and k not in foreign_keys})
            out[layout.labels[label]].append(doc)
    return out


def edges(data: FieldService, layout: Layout) -> dict[str, list[dict[str, Any]]]:
    """The edges of each edge collection."""
    out: dict[str, list[dict[str, Any]]] = {name: [] for name in layout.relationships.values()}
    for relationship, (source, target) in RELATIONSHIPS.items():
        for ticket in data.records["Ticket"]:
            edge = {
                "_from": f"{layout.labels['Ticket']}/{ticket['key']}",
                "_to": f"{layout.labels[target]}/{ticket[source]}",
            }
            if layout.labelled:
                edge["kind"] = relationship
            out[layout.relationships[relationship]].append(edge)
    return out


def mapping(layout: Layout) -> MappingBundle:
    """The layout's mapping, in the shape ``arangodb-schema-analyzer`` exports,
    with the text view that schema acquisition records."""

    def kind(value: str) -> dict[str, str]:
        return {"typeField": "kind", "typeValue": value} if layout.labelled else {}

    def text_indexes(label: str) -> dict[str, Any]:
        entry = {"view": layout.view, "analyzer": ANALYZER, "fields": ["body"]}
        return {"textIndexes": [entry]} if "body" in PROPERTIES[label] else {}

    entity_style = "LABEL" if layout.labelled else "COLLECTION"
    edge_style, edge_key = (
        ("GENERIC_WITH_TYPE", "collectionName")
        if layout.labelled
        else ("DEDICATED_COLLECTION", "edgeCollectionName")
    )
    return MappingBundle(
        conceptual_schema={
            "entities": [
                {"name": label, "labels": [label], "properties": [{"name": p} for p in properties]}
                for label, properties in PROPERTIES.items()
            ],
            "relationships": [
                {"type": relationship, "fromEntity": "Ticket", "toEntity": target, "properties": []}
                for relationship, (_, target) in RELATIONSHIPS.items()
            ],
            "properties": [],
        },
        physical_mapping={
            "entities": {
                label: {
                    "style": entity_style,
                    "collectionName": name,
                    **kind(label),
                    "properties": {p: {"field": p} for p in PROPERTIES[label]},
                    **text_indexes(label),
                }
                for label, name in layout.labels.items()
            },
            "relationships": {
                relationship: {"style": edge_style, edge_key: name, **kind(relationship)}
                for relationship, name in layout.relationships.items()
            },
        },
        metadata={},
    )


def load(db: Any, data: FieldService, layout: Layout, *, vector_lists: int | None = None) -> None:
    """Create the layout's collections, geo index and text view in *db*, which
    must hold none of them.

    *vector_lists* also builds the vector index, with that many lists: one
    list makes its answers exact. It needs a server with vector indexes on.
    """
    for name, docs in documents(data, layout).items():
        db.create_collection(name).import_bulk(docs, on_duplicate="error", halt_on_error=True)
    for name, rows in edges(data, layout).items():
        db.create_collection(name, edge=True).import_bulk(rows, halt_on_error=True)
    db.collection(layout.labels["Site"]).add_index({"type": "geo", "fields": ["location"], "geoJson": True})
    texts = sorted({layout.labels[label] for label, names in PROPERTIES.items() if "body" in names})
    if vector_lists is not None:
        for name in texts:
            # Sparse, because a record without an embedding is refused otherwise.
            db.collection(name).add_index(
                {
                    "type": "vector",
                    "fields": ["bodyEmbedding"],
                    "sparse": True,
                    "params": {"metric": "cosine", "dimension": DIMENSIONS, "nLists": vector_lists},
                }
            )
    link = {"fields": {"body": {"analyzers": [ANALYZER]}}}
    db.create_arangosearch_view(layout.view, properties={"links": dict.fromkeys(texts, link)})
    _wait_until_searchable(db, data, layout)


def _wait_until_searchable(db: Any, data: FieldService, layout: Layout) -> None:
    """A view is filled in the background: wait until it holds every record of
    the labels it indexes. A null body is in the view; a missing one is not."""
    expected = sum("body" in r for r in data.records["Ticket"] + data.records["Note"])
    query = "FOR d IN @@view SEARCH true OPTIONS { waitForSync: true } COLLECT WITH COUNT INTO n RETURN n"
    found: list[int] = []
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        found = list(db.aql.execute(query, bind_vars={"@view": layout.view}))
        if found == [expected]:
            return
        time.sleep(0.2)
    raise TimeoutError(f"view {layout.view} holds {found} texts after 60 s, expected {expected}")


# ---------------------------------------------------------------------------
# Vectors
# ---------------------------------------------------------------------------


def cosine(a: Iterable[float], b: Iterable[float]) -> float:
    a, b = list(a), list(b)
    return sum(x * y for x, y in zip(a, b, strict=True)) / (math.hypot(*a) * math.hypot(*b))


def nearest(data: FieldService, label: str, query: Iterable[float], k: int) -> list[str]:
    """The exact *k* nearest records of *label* by cosine similarity, nearest first."""
    query = list(query)
    scored = [
        (-cosine(query, r["bodyEmbedding"]), r["key"]) for r in data.records[label] if r.get("bodyEmbedding")
    ]
    return [key for _, key in sorted(scored)[:k]]
