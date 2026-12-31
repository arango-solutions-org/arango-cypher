"""Pre-flight entity resolution for the NL→Cypher pipeline (WP-25.2).

Before invoking the LLM, extract candidate entity mentions from the user
question (quoted strings, Title-Case phrases, capitalized proper nouns)
and try to resolve each one against the connected database's string
properties (``name``, ``title``, ``label``, …).  The resolved mentions
are rendered into :class:`PromptBuilder.resolved_entities` as a
``## Resolved entities`` section that sits between the schema and the
question — the LLM then writes its WHERE clauses against the *actual*
database strings ("Forrest Gump") instead of the user's wording
("Forest Gump").

Per PRD §1.2 the LLM still only sees conceptual schema details: the
resolved value is a property **value** (``"Forrest Gump"``), never a
collection name, type discriminator, or physical mapping detail.

The module degrades gracefully when no ``db`` handle is configured —
:meth:`EntityResolver.resolve` returns ``[]`` and the prompt reverts
to its pre-WP-25.2 shape.
"""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any

from arango_query_core.mapping import MappingBundle, MappingResolver

from ._core import _entity_stem_match

logger = logging.getLogger(__name__)


# --- Resolution-probe safety limits (config over hardcoding) -----------------
#
# Entity resolution runs a per-(label × property) AQL probe that, in the
# general case, full-scans a collection and computes ``LEVENSHTEIN_DISTANCE``
# for every string value. Two pathologies make that catastrophic on real
# databases:
#
#   1. Large free-text fields (e.g. a ``chunks.text`` document store): the
#      Levenshtein cost is O(len²) per row, so a single probe can run for
#      minutes and trip the driver's read timeout — surfacing to the user as
#      a "stuck" NL→Cypher call.
#   2. Very large collections that aren't even the entity the user means.
#
# These limits bound every probe so a mis-scoped or oversized lookup degrades
# to "no match" in seconds instead of hanging. All three are overridable via
# environment variables for dev/staging/prod tuning.
_DEFAULT_PROBE_TIMEOUT_S = 5.0
"""Per-probe AQL ``maxRuntime`` (seconds). A probe exceeding this is killed by
the server and treated as "no match". ``0`` disables the cap."""

_DEFAULT_MAX_VALUE_LENGTH = 512
"""Stored string values longer than this are skipped *inside* the probe before
the expensive Levenshtein step. Entity names/titles are short; this prunes
free-text blobs cheaply. ``0`` disables the filter."""

_DEFAULT_MAX_SCAN_COLLECTION_SIZE = 0
"""When > 0, probes against collections larger than this are skipped *unless* a
supporting index covers the field. ``0`` (default) disables the size gate so
legitimate large entity collections (e.g. a multi-million-node vertex store)
are still resolved — the timeout + value-length filter remain the safety net."""

_SCAN_TOPK = 200
"""Rows returned by a single per-collection scan. The scan computes a score for
every row and returns the top ``_SCAN_TOPK`` so the best match for each
type-discriminator value (e.g. each LABEL sharing one collection) is captured in
one pass. 200 comfortably covers the distinct exact/near matches for a mention
without materialising a huge cursor."""

_DEFAULT_WORD_FUZZY_THRESHOLD = 0.8
"""Minimum similarity for the word-level typo pass (see
:meth:`EntityResolver._scan_words`). Stricter than the whole-value
``fuzzy_threshold`` (0.7) because a value holds many words a mention can collide
with: 0.8 lets one edit through in a 5+ letter word ("Matrx" → "Matrix") but not
in a 4-letter one ("Hanx" / "Hank")."""

_WORD_FUZZY_WEIGHT = 0.8
"""Down-weight of a word-level match, so it ranks below a whole-value fuzzy
match (``× 0.9``) and a substring match (0.85) of the same quality."""

_WORD_SPLIT = r"[^\w]+"
"""What separates words, for the word-level pass: any run of non-word
characters. The AQL side (``REGEX_SPLIT``) and the Python side (the mention)
both treat a word character as Unicode-aware, so "Königlich" is one word on
both."""

_DEFAULT_TOTAL_BUDGET_S = 8.0
"""Wall-clock ceiling for an entire :meth:`EntityResolver.resolve` call. Once
exceeded, probing stops and the best matches found so far are returned. This
bounds aggregate latency even when an unscoped schema would otherwise fan out
into dozens of full-collection probes (a non-exact hit doesn't early-exit, so
without a budget it would scan every label). ``0`` disables the ceiling."""


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return max(0.0, float(raw))
    except ValueError:
        logger.warning("Invalid %s=%r; falling back to %s", name, raw, default)
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        logger.warning("Invalid %s=%r; falling back to %s", name, raw, default)
        return default


_INDEXABLE_TYPES: frozenset[str] = frozenset(
    {"persistent", "hash", "skiplist", "inverted", "arangosearch", "primary"}
)
"""Index types whose leading field can accelerate (or at least make tractable)
an equality/prefix lookup on a property. Used by the optional size gate to
decide whether a large collection is still cheap enough to probe."""


_STRING_PROPERTY_CANDIDATES: tuple[str, ...] = (
    "name",
    "title",
    "label",
    "fullName",
    "full_name",
    "displayName",
    "display_name",
    "companyName",
    "company_name",
    "productName",
    "product_name",
    # WP-S2b: identifier/symbol-style fields. A mention may be a ticker or code
    # (often parenthesized, e.g. "Cincinnati Financial (CINF)"); probing these
    # lets an exact symbol match resolve even when the long name doesn't.
    "ticker",
    "symbol",
    "code",
    "id",
)
"""Legacy fallback list of property names likely to hold resolvable strings.

Used only when the analyzer has NOT classified a property's semantic ``role``;
role-based selection (see ``_RESOLVABLE_ROLE_PRIORITY``) is preferred because it
is domain-agnostic — a ticker resolves because it is an ``identifier``, not
because it is literally named "ticker".
"""

# Roles (from ``schema_acquire``) that are worth probing for entity-name
# resolution, in priority order. Identifiers first (exact, high-signal), then
# human-readable names, then free text.
_RESOLVABLE_ROLE_PRIORITY: dict[str, int] = {
    "identifier": 0,
    "name": 1,
    "label": 1,
    "free_text": 2,
    "other": 3,
}
# Roles that must NEVER be probed as entity-name targets.
_NON_RESOLVABLE_ROLES: frozenset[str] = frozenset({"categorical", "temporal", "numeric", "boolean"})
_ROLE_OTHER = "other"


_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "the",
        "and",
        "or",
        "but",
        "is",
        "are",
        "was",
        "were",
        "in",
        "on",
        "at",
        "of",
        "to",
        "from",
        "with",
        "by",
        "for",
        "as",
        "who",
        "what",
        "when",
        "where",
        "why",
        "how",
        "which",
        "that",
        "all",
        "any",
        "some",
        "each",
        "every",
        "both",
        "find",
        "list",
        "show",
        "get",
        "return",
        "count",
        "how many",
        "give me",
        "tell me",
        "i",
        "me",
        "my",
        "we",
        "our",
        "you",
        "your",
    }
)


_SENTENCE_INITIAL_FILLERS: frozenset[str] = frozenset(
    {
        "did",
        "does",
        "do",
        "has",
        "have",
        "had",
        "is",
        "are",
        "was",
        "were",
        "can",
        "could",
        "should",
        "would",
        "will",
        "shall",
        "may",
        "might",
        "who",
        "what",
        "when",
        "where",
        "why",
        "how",
        "which",
        "that",
        "find",
        "list",
        "show",
        "get",
        "return",
        "count",
        "give",
        "tell",
        "please",
        "let",
        "i",
        "we",
    }
)
"""Lowercased function words that, when they appear sentence-initial and get
auto-capitalized by convention, should NOT be treated as entity mentions.

So ``"Did Tom Hanks act in X?"`` resolves to ``["Tom Hanks", "X"]``, not
``["Did Tom Hanks", "X"]``.
"""


@dataclass
class ResolvedEntity:
    """One resolved (mention → database value) mapping."""

    mention: str
    label: str
    property: str
    value: str
    score: float = 0.0
    # Other labels that store the SAME value at an equally-strong (exact) match
    # in the same physical collection. A token like "cinf" can exist as both
    # COMP and ORG; surfacing the alternatives lets the LLM pick the label
    # consistent with the relationships in its query (e.g. Has_Stake_In's
    # domain) instead of being locked to whichever label sorted first.
    alt_labels: tuple[str, ...] = ()
    # The labels the question names ("suppliers" -> Supplier), when the match
    # is on none of them: "Show suppliers from Germny" matching only
    # Customer.country. The value is still the right spelling, but the label
    # is not what was asked, so the prompt renders a value correction only
    # (issue #33). Empty when the question names no label or the match is on
    # one it names.
    question_labels: tuple[str, ...] = ()


_FUZZY_INDEX_TYPES: frozenset[str] = frozenset({"inverted", "arangosearch"})
"""Index types that make fuzzy/text matching (``NGRAM_MATCH``, ``PHRASE``,
``LEVENSHTEIN_MATCH`` via ``SEARCH``) tractable on a property. A property covered
by one of these does not trigger an :class:`IndexAdvisory`."""


@dataclass
class IndexAdvisory:
    """A suggestion to add an ArangoSearch/inverted index for fuzzy matching.

    Emitted (WP-S3) when the resolver runs a fuzzy name probe against a property
    that has no inverted/ArangoSearch coverage — i.e. the probe is a full
    collection scan computing ``LEVENSHTEIN_DISTANCE`` per row. Mirrors the
    transpiler's missing-VCI advisory: the service/UI can surface it and offer
    one-click index creation.
    """

    collection: str
    field: str
    reason: str = "fuzzy name matching falls back to a full collection scan"

    def suggested_inverted_index(self) -> dict[str, Any]:
        """A python-arango ``add_index`` spec for an inverted index with a
        text analyzer on :attr:`field` (the minimum that accelerates fuzzy
        lookups)."""
        return {
            "type": "inverted",
            "name": f"idx_fuzzy_{self.field}",
            "fields": [{"name": self.field, "analyzer": "text_en"}],
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "collection": self.collection,
            "field": self.field,
            "reason": self.reason,
            "suggestedIndex": self.suggested_inverted_index(),
        }


class EntityResolver:
    """Extracts entity mentions from a question and resolves them against the DB.

    The resolver is safe to use offline: when ``db`` is ``None`` every call
    to :meth:`resolve` returns ``[]`` so the pipeline falls back to its
    pre-WP-25.2 zero-shot prompt.  Unit tests therefore never need a live
    database — they mock the ``db`` handle or pass ``None``.
    """

    def __init__(
        self,
        *,
        db: Any | None = None,
        mapping: MappingBundle | None = None,
        max_candidates: int = 5,
        min_score: float = 0.5,
        fuzzy_threshold: float = 0.7,
        word_fuzzy_threshold: float = _DEFAULT_WORD_FUZZY_THRESHOLD,
        probe_timeout: float | None = None,
        max_value_length: int | None = None,
        max_scan_collection_size: int | None = None,
        total_budget: float | None = None,
    ) -> None:
        """Initialize a resolver.

        Args:
            db: A python-arango ``StandardDatabase`` (or compatible mock).
                When ``None``, :meth:`resolve` returns ``[]``.
            mapping: The :class:`~arango_query_core.mapping.MappingBundle`
                for the dataset.  Required for any actual resolution.
            max_candidates: Cap on candidate mentions per question.
            min_score: Final-score floor — resolutions below this are
                dropped.  Default 0.5 keeps low-confidence guesses out.
            fuzzy_threshold: Minimum normalized similarity (1 −
                edit-distance / max-length) at which the AQL
                ``LEVENSHTEIN_DISTANCE`` branch contributes to the
                final score.  0.7 ≈ "≤ 30 % of characters differ"; this
                catches single-character typos in 4+ char names
                ("Forest"/"Forrest") and 1–2 char drops in 7+ char
                names ("Tom Hank"/"Tom Hanks") without lighting up on
                wholly unrelated strings.  The fuzzy contribution is
                also down-weighted by ``0.9`` so an exact (1.00) or
                substring (0.85) hit always wins when both fire.
            word_fuzzy_threshold: Minimum similarity for the word-level
                pass, which compares the mention with each run of as many
                words in a value, so a typo in one word of a longer value
                still resolves ("Matrx" → "The Matrix"). It runs only when
                no other strategy matched. Default 0.8 (see
                :data:`_DEFAULT_WORD_FUZZY_THRESHOLD`); ``0`` disables it.
            probe_timeout: Per-probe AQL ``maxRuntime`` in seconds. A probe
                that exceeds this is killed server-side and treated as
                "no match", so a mis-scoped/oversized lookup degrades in
                seconds instead of hanging on the driver read timeout.
                ``None`` → env ``ARANGO_CYPHER_ER_PROBE_TIMEOUT_S`` →
                default ``5.0``. ``0`` disables the cap.
            max_value_length: Stored string values longer than this are
                skipped inside the probe before the expensive Levenshtein
                step, so free-text fields can't blow up the scan.
                ``None`` → env ``ARANGO_CYPHER_ER_MAX_VALUE_LENGTH`` →
                default ``512``. ``0`` disables the filter.
            max_scan_collection_size: When > 0, probes against collections
                larger than this are skipped unless a supporting index
                covers the field. ``None`` → env
                ``ARANGO_CYPHER_ER_MAX_SCAN_COLLECTION_SIZE`` → default
                ``0`` (gate disabled; rely on timeout + value-length).
            total_budget: Wall-clock ceiling (seconds) for the whole
                :meth:`resolve` call; probing stops once exceeded and the
                best-so-far matches are returned. ``None`` → env
                ``ARANGO_CYPHER_ER_TOTAL_BUDGET_S`` → default ``8.0``.
                ``0`` disables the ceiling.
        """
        self.db = db
        self.mapping = mapping
        self.max_candidates = max_candidates
        self.min_score = min_score
        self.fuzzy_threshold = fuzzy_threshold
        self.word_fuzzy_threshold = max(0.0, word_fuzzy_threshold)
        self.probe_timeout = (
            _env_float("ARANGO_CYPHER_ER_PROBE_TIMEOUT_S", _DEFAULT_PROBE_TIMEOUT_S)
            if probe_timeout is None
            else max(0.0, probe_timeout)
        )
        self.max_value_length = (
            _env_int("ARANGO_CYPHER_ER_MAX_VALUE_LENGTH", _DEFAULT_MAX_VALUE_LENGTH)
            if max_value_length is None
            else max(0, max_value_length)
        )
        self.max_scan_collection_size = (
            _env_int(
                "ARANGO_CYPHER_ER_MAX_SCAN_COLLECTION_SIZE",
                _DEFAULT_MAX_SCAN_COLLECTION_SIZE,
            )
            if max_scan_collection_size is None
            else max(0, max_scan_collection_size)
        )
        self.total_budget = (
            _env_float("ARANGO_CYPHER_ER_TOTAL_BUDGET_S", _DEFAULT_TOTAL_BUDGET_S)
            if total_budget is None
            else max(0.0, total_budget)
        )
        self._cache: dict[tuple[int, str], list[ResolvedEntity]] = {}
        self._count_cache: dict[str, int | None] = {}
        self._indexed_fields_cache: dict[str, set[str]] = {}
        self._fuzzy_fields_cache: dict[str, set[str]] = {}
        # WP-S2 perf: cache one scan per (collection, field, mention) → best
        # match bucketed by type-discriminator value. Many LABEL-style entities
        # share a physical collection (e.g. 19 types on ``Node``); scanning it
        # once per mention instead of once per label keeps resolution inside the
        # time budget on large multi-type graphs.
        self._scan_cache: dict[tuple[str, str, str], dict[str, tuple[str, float]]] = {}
        # WP-S3: ArangoSearch/inverted-index advisories collected during
        # resolution (deduped by (collection, field)). Read by the service/UI
        # to offer one-click index creation, mirroring the missing-VCI flow.
        self.advisories: list[IndexAdvisory] = []
        self._advisory_keys: set[tuple[str, str]] = set()
        self._schema_labels: set[str] = self._collect_schema_labels(mapping)
        self._resolver: MappingResolver | None = MappingResolver(mapping) if mapping is not None else None

    def _collect_schema_labels(self, mapping: MappingBundle | None) -> set[str]:
        """Return the lowercased set of conceptual labels + relationship types.

        Used by :meth:`extract_candidates` to reject schema-keyword
        false positives like "Person" in "Find all Person nodes".
        """
        if mapping is None:
            return set()
        labels: set[str] = set()
        cs = mapping.conceptual_schema or {}
        pm = mapping.physical_mapping or {}

        ents = cs.get("entities", [])
        if isinstance(ents, list):
            for e in ents:
                if isinstance(e, dict) and e.get("name"):
                    labels.add(str(e["name"]).lower())
        etypes = cs.get("entityTypes", [])
        if isinstance(etypes, list):
            labels.update(str(x).lower() for x in etypes if x)
        rels = cs.get("relationships", [])
        if isinstance(rels, list):
            for r in rels:
                if isinstance(r, dict) and r.get("type"):
                    labels.add(str(r["type"]).lower())
        rtypes = cs.get("relationshipTypes", [])
        if isinstance(rtypes, list):
            labels.update(str(x).lower() for x in rtypes if x)

        if isinstance(pm.get("entities"), dict):
            labels.update(k.lower() for k in pm["entities"])
        if isinstance(pm.get("relationships"), dict):
            labels.update(k.lower() for k in pm["relationships"])
        return labels

    def extract_candidates(self, question: str) -> list[str]:
        """Return a conservative list of candidate entity mentions.

        Extraction order (de-duplicated, max ``max_candidates``):

        1. Quoted substrings (single or double quotes).
        2. Consecutive Title-Case phrases of ≥2 tokens
           (``Tom Hanks``, ``The Matrix``).
        3. Single capitalized tokens that are not schema labels, not
           sentence-initial fillers, and not stop-words.

        The goal is high precision: better to miss a candidate than to
        drown the LLM in noise.  Schema keywords (``Person``, ``Movie``,
        ``ACTED_IN``) are explicitly rejected so `"Find all Person nodes"`
        doesn't resolve `"Person"` against itself.
        """
        if not question:
            return []

        seen: set[str] = set()
        out: list[str] = []

        def _valid(cand: str) -> bool:
            key = cand.lower()
            if not cand or key in seen:
                return False
            if key in self._schema_labels or key in _STOPWORDS:
                return False
            return len(cand) >= 2

        def _add(cand: str) -> None:
            cand = cand.strip().strip(".,;:!?")
            if not _valid(cand):
                return
            seen.add(cand.lower())
            out.append(cand)

        def _strip_sentence_initial_filler(phrase: str, offset: int) -> str:
            """Drop a leading filler token when the phrase is sentence-initial.

            ``"Did Tom Hanks"`` at offset 0 or after a sentence break becomes
            ``"Tom Hanks"``; ``"Tom Hanks"`` mid-sentence passes through.
            """
            tokens = phrase.split()
            if not tokens:
                return phrase
            first_low = tokens[0].lower()
            is_initial = (
                offset == 0
                or (offset >= 2 and question[offset - 2] in ".!?\n")
                or (offset >= 1 and question[offset - 1] == "\n")
            )
            if is_initial and first_low in _SENTENCE_INITIAL_FILLERS and len(tokens) > 1:
                return " ".join(tokens[1:])
            return phrase

        # Parenthesized ticker/symbol, e.g. "Cincinnati Financial (CINF)".
        # Captured first (and thus probed first) because an exact symbol match
        # is a stronger signal than a fuzzy long-name match (WP-S2b).
        for m in re.finditer(r"\(([A-Z][A-Z0-9.&-]{0,9})\)", question):
            _add(m.group(1))

        for m in re.finditer(r'"([^"]+)"|\'([^\']+)\'', question):
            _add(m.group(1) or m.group(2) or "")

        for m in re.finditer(
            r"\b([A-Z][a-zA-Z0-9]*(?:\s+(?:of|the|and|de|la|von|van)\s+[A-Z][a-zA-Z0-9]*"
            r"|\s+[A-Z][a-zA-Z0-9]*)+)\b",
            question,
        ):
            _add(_strip_sentence_initial_filler(m.group(1), m.start()))

        multi_word_tokens_lower: set[str] = set()
        for cand in out:
            for tok in cand.split():
                if len(tok) >= 2:
                    multi_word_tokens_lower.add(tok.lower())

        for m in re.finditer(r"\b([A-Z][a-zA-Z0-9_-]{2,})\b", question):
            tok = m.group(1)
            low = tok.lower()
            if low in multi_word_tokens_lower:
                continue
            start = m.start()
            is_initial = start == 0 or (start >= 1 and question[start - 1] in ".!?\n ")
            if is_initial and low in _SENTENCE_INITIAL_FILLERS:
                continue
            _add(tok)

        return out[: self.max_candidates]

    def _resolve_properties_for(self, label: str) -> list[str]:
        """Return string-property names to query for *label*, best first.

        Prefers the analyzer's domain-agnostic semantic ``role`` when present:
        probe ``identifier`` fields first (exact, high-signal), then ``name`` /
        ``free_text`` (fuzzy), and never probe ``categorical`` / ``temporal`` /
        ``numeric`` / ``boolean`` fields for entity-name resolution. When no
        role metadata is available (older mappings / fixtures), falls back to the
        legacy field-name heuristic (:data:`_STRING_PROPERTY_CANDIDATES`).
        """
        if self.mapping is None:
            return list(_STRING_PROPERTY_CANDIDATES)
        pm = self.mapping.physical_mapping or {}
        entity_map = pm.get("entities", {}) if isinstance(pm.get("entities"), dict) else {}
        decl = entity_map.get(label, {}) if isinstance(entity_map, dict) else {}
        props_meta = decl.get("properties", {}) if isinstance(decl, dict) else {}

        declared_names: list[str] = []
        roles: dict[str, str] = {}
        if isinstance(props_meta, dict):
            for name, meta in props_meta.items():
                if isinstance(meta, dict):
                    ptype = str(meta.get("type", "string")).lower()
                    role = meta.get("role")
                    if isinstance(role, str) and role:
                        roles[name] = role
                    if ptype in ("string", "str", "text"):
                        declared_names.append(name)
                elif isinstance(meta, str):
                    if meta.lower() in ("string", "str", "text"):
                        declared_names.append(name)

        # Role-driven selection (domain-agnostic) when the analyzer classified
        # at least one property.
        if roles:
            ranked: list[tuple[int, str]] = []
            for name in declared_names:
                role = roles.get(name, _ROLE_OTHER)
                if role in _NON_RESOLVABLE_ROLES:
                    continue
                ranked.append((_RESOLVABLE_ROLE_PRIORITY.get(role, 3), name))
            ranked.sort(key=lambda x: (x[0], x[1]))
            return [name for _, name in ranked]

        # Legacy fallback: order by the known-good field-name list.
        ordered: list[str] = []
        seen: set[str] = set()
        for cand in _STRING_PROPERTY_CANDIDATES:
            if cand in declared_names and cand not in seen:
                ordered.append(cand)
                seen.add(cand)
        for name in declared_names:
            if name not in seen:
                ordered.append(name)
                seen.add(name)
        return ordered or list(_STRING_PROPERTY_CANDIDATES)

    def _entity_labels(self) -> list[str]:
        """All conceptual entity labels present in the mapping."""
        if self.mapping is None:
            return []
        cs = self.mapping.conceptual_schema or {}
        pm = self.mapping.physical_mapping or {}
        labels: list[str] = []
        seen: set[str] = set()

        ents = cs.get("entities", [])
        if isinstance(ents, list):
            for e in ents:
                if isinstance(e, dict) and e.get("name"):
                    name = str(e["name"])
                    if name not in seen:
                        labels.append(name)
                        seen.add(name)
        if not labels:
            etypes = cs.get("entityTypes", [])
            if isinstance(etypes, list):
                for name in etypes:
                    if isinstance(name, str) and name not in seen:
                        labels.append(name)
                        seen.add(name)
        if not labels and isinstance(pm.get("entities"), dict):
            for name in pm["entities"]:
                if name not in seen:
                    labels.append(name)
                    seen.add(name)
        return labels

    def _named_labels_first(self, question: str, labels: list[str]) -> list[str]:
        """*labels* with those the question names ("suppliers" → Supplier)
        first, in the order the question names them.

        Several labels often hold the same value in a shared kind of field
        (``Customer.country`` and ``Supplier.country`` both hold "Germany"),
        and the first label probed wins a tie. The resolution then tells the
        model which label to use, so "Show suppliers from Germny" must resolve
        on ``Supplier``, not on whichever label the mapping lists first. A
        strictly better match on another label still wins.
        """
        named = self._labels_named_in(question, labels)
        return named + [label for label in labels if label not in named]

    @staticmethod
    def _labels_named_in(question: str, labels: list[str]) -> list[str]:
        """The *labels* the question names ("suppliers" → Supplier), in the
        order it names them."""
        by_name = {label.lower(): label for label in labels}
        named: list[str] = []
        for word in re.findall(r"[^\W\d_]+", question):
            label = _entity_stem_match(word, by_name)
            if label is not None and label not in named:
                named.append(label)
        return named

    def resolve(self, question: str) -> list[ResolvedEntity]:
        """Resolve each extracted candidate against the database.

        Returns an empty list when no DB is configured.  Otherwise, for
        each candidate, iterates over entity labels and their string
        properties, keeps the best match above ``min_score``, and caches
        results for subsequent calls with the same question.
        """
        if self.db is None or self.mapping is None:
            return []

        cache_key = (id(self.mapping), question)
        if cache_key in self._cache:
            return self._cache[cache_key]

        candidates = self.extract_candidates(question)
        if not candidates:
            self._cache[cache_key] = []
            return []

        all_labels = self._entity_labels()
        named = self._labels_named_in(question, all_labels)
        labels = named + [label for label in all_labels if label not in named]
        deadline = time.monotonic() + self.total_budget if self.total_budget > 0 else None
        resolved: list[ResolvedEntity] = []
        for mention in candidates:
            if deadline is not None and time.monotonic() >= deadline:
                logger.info(
                    "EntityResolver: total budget (%.1fs) exhausted; "
                    "returning %d match(es) before resolving %r",
                    self.total_budget,
                    len(resolved),
                    mention,
                )
                break
            best = self._resolve_single(mention, labels, deadline=deadline)
            if best is not None and best.score >= self.min_score:
                if named and best.label not in named and not set(best.alt_labels) & set(named):
                    best.question_labels = tuple(named)
                resolved.append(best)

        self._cache[cache_key] = resolved
        return resolved

    def _resolve_single(
        self,
        mention: str,
        labels: list[str],
        deadline: float | None = None,
    ) -> ResolvedEntity | None:
        """Probe each ``label × property`` pair and return the best hit, if any.

        Stops early when an exact (≥ 0.99) match is found or the optional
        ``deadline`` (a :func:`time.monotonic` timestamp) is reached, in
        which case the best match found so far is returned.
        """
        best: ResolvedEntity | None = None
        for label in labels:
            for prop in self._resolve_properties_for(label):
                if deadline is not None and time.monotonic() >= deadline:
                    return best
                hit = self._query_label_property(label, prop, mention)
                if hit is None:
                    continue
                value, score = hit
                if best is None or score > best.score:
                    best = ResolvedEntity(
                        mention=mention,
                        label=label,
                        property=prop,
                        value=value,
                        score=score,
                    )
                if best is not None and best.score >= 0.99:
                    best.alt_labels = self._tied_labels(mention, best, labels)
                    return best
        return best

    def _tied_labels(
        self,
        mention: str,
        best: ResolvedEntity,
        labels: list[str],
    ) -> tuple[str, ...]:
        """Other labels in ``best``'s physical collection that store the same
        value at an exact match.

        Cheap: the collection scan is already cached, so this is a series of
        in-memory bucket look-ups — it never probes another collection, so the
        early-stop budget protection is preserved.
        """
        if self._resolver is None:
            return ()
        try:
            best_coll = (self._resolver.resolve_entity(best.label) or {}).get("collectionName") or best.label
        except Exception:
            return ()
        alts: list[str] = []
        for label in labels:
            if label == best.label:
                continue
            try:
                emap = self._resolver.resolve_entity(label) or {}
            except Exception:
                continue
            if (emap.get("collectionName") or label) != best_coll:
                continue
            if best.property not in self._resolve_properties_for(label):
                continue
            bucket = self._scan_collection_field(best_coll, best.property, emap.get("typeField"), mention)
            type_value = emap.get("typeValue")
            entry = bucket.get(str(type_value)) if emap.get("typeField") and type_value else bucket.get("")
            if entry and entry[0] == best.value and entry[1] >= 0.99:
                alts.append(label)
        return tuple(alts)

    def _collection_count(self, collection: str) -> int | None:
        """Return ``collection``'s document count (cached), or ``None``.

        ArangoDB maintains the count as a O(1) counter, so this is cheap.
        Any failure (missing handle, permission, mock without
        ``.collection``) yields ``None`` — callers must treat that as
        "unknown" and never block resolution on it.
        """
        if collection in self._count_cache:
            return self._count_cache[collection]
        count: int | None = None
        try:
            count = int(self.db.collection(collection).count())  # type: ignore[union-attr]
        except Exception as exc:
            logger.debug("count() unavailable for %r: %s", collection, exc)
            count = None
        self._count_cache[collection] = count
        return count

    def _indexed_fields(self, collection: str) -> set[str]:
        """Return the set of leading index fields on ``collection`` (cached).

        Only the *first* field of each lookup-capable index is reported,
        since a compound index can only accelerate a single-field equality
        on its leading attribute. Any failure yields an empty set, which
        the size gate treats as "no supporting index".
        """
        if collection in self._indexed_fields_cache:
            return self._indexed_fields_cache[collection]
        fields: set[str] = set()
        try:
            for idx in self.db.collection(collection).indexes():  # type: ignore[union-attr]
                if not isinstance(idx, dict):
                    continue
                if str(idx.get("type", "")).lower() not in _INDEXABLE_TYPES:
                    continue
                idx_fields = idx.get("fields") or []
                if isinstance(idx_fields, list) and idx_fields:
                    first = idx_fields[0]
                    if isinstance(first, str):
                        fields.add(first)
        except Exception as exc:
            logger.debug("indexes() unavailable for %r: %s", collection, exc)
            fields = set()
        self._indexed_fields_cache[collection] = fields
        return fields

    def _fuzzy_index_fields(self, collection: str) -> set[str]:
        """Fields covered by an inverted/ArangoSearch index on ``collection``.

        These are the indexes that make ``SEARCH``-based fuzzy/text matching
        tractable. A field in this set does not warrant an :class:`IndexAdvisory`.
        Any failure yields an empty set ("no fuzzy coverage").
        """
        if collection in self._fuzzy_fields_cache:
            return self._fuzzy_fields_cache[collection]
        fields: set[str] = set()
        try:
            for idx in self.db.collection(collection).indexes():  # type: ignore[union-attr]
                if not isinstance(idx, dict):
                    continue
                if str(idx.get("type", "")).lower() not in _FUZZY_INDEX_TYPES:
                    continue
                for f in idx.get("fields") or []:
                    if isinstance(f, str):
                        fields.add(f)
                    elif isinstance(f, dict) and isinstance(f.get("name"), str):
                        fields.add(f["name"])
        except Exception as exc:
            logger.debug("indexes() unavailable for %r: %s", collection, exc)
            fields = set()
        self._fuzzy_fields_cache[collection] = fields
        return fields

    def _maybe_advise_index(self, collection: str, field_name: str) -> None:
        """Record an ArangoSearch advisory when ``collection.field_name`` has no
        inverted/ArangoSearch coverage (so fuzzy matching scans the collection)."""
        key = (collection, field_name)
        if key in self._advisory_keys:
            return
        if field_name in self._fuzzy_index_fields(collection):
            return
        self._advisory_keys.add(key)
        self.advisories.append(IndexAdvisory(collection=collection, field=field_name))
        logger.info(
            "EntityResolver: fuzzy probe on %r.%r has no inverted/ArangoSearch index; emitting advisory",
            collection,
            field_name,
        )

    def _should_skip_collection(self, collection: str, field_name: str) -> bool:
        """Decide whether to skip a probe on an oversized collection.

        Returns ``True`` only when the optional size gate is enabled
        (:attr:`max_scan_collection_size` > 0), the collection's known
        count exceeds the threshold, AND no index covers ``field_name``.
        Unknown counts (``None``) never skip — the per-probe timeout and
        value-length filter remain the safety net for those.
        """
        if self.max_scan_collection_size <= 0:
            return False
        count = self._collection_count(collection)
        if count is None or count <= self.max_scan_collection_size:
            return False
        if field_name in self._indexed_fields(collection):
            return False
        logger.info(
            "EntityResolver: skipping probe on oversized collection %r (%d docs > %d, no index on %r)",
            collection,
            count,
            self.max_scan_collection_size,
            field_name,
        )
        return True

    def _query_label_property(
        self,
        label: str,
        prop: str,
        mention: str,
    ) -> tuple[str, float] | None:
        """Execute a single resolution query: ``label.prop`` ≈ ``mention``.

        Resolution goes through :class:`MappingResolver` so both
        ``COLLECTION`` (collection name == label) and ``LABEL`` (multiple
        labels share a physical collection, distinguished by a
        ``typeField``/``typeValue`` discriminator) styles are handled
        without the caller needing to know which style is in play.

        Combines four scoring strategies in pure AQL:

        * **exact** (1.00) — case-insensitive equality.
        * **contains** (0.85) — DB value contains the mention as a substring.
        * **reverse** (0.70) — mention contains the DB value as a substring.
        * **fuzzy**   (≤ 0.90) — ``LEVENSHTEIN_DISTANCE`` normalized by
          the longer of the two strings, gated by
          :attr:`fuzzy_threshold` and down-weighted by ``0.9`` so an
          exact / substring hit always wins when both fire.  This is
          the path that catches typos like "Forest Gump" → "Forrest
          Gump" against a live DB.

        The final ``score`` is ``MAX(exact, contains, reverse, fuzzy)``. When
        none of them matches, a fifth strategy runs:

        * **word**    (≤ 0.80) — the same edit distance against each run of
          as many words in the value as the mention has, gated by
          :attr:`word_fuzzy_threshold` and down-weighted by ``0.8``. This
          catches a typo in one word of a longer value ("Matrx" → "The
          Matrix"), which the whole-value comparison cannot.

        We keep the initial implementation pure-AQL to avoid a hard
        dependency on ArangoSearch view creation; the resolver can be
        upgraded to SEARCH/BM25/NGRAM later without changing this
        public contract.
        """
        if self._resolver is None or self.db is None:
            return None

        try:
            emap = self._resolver.resolve_entity(label)
        except Exception:
            return None

        collection = emap.get("collectionName") or label
        if not collection:
            return None

        type_field = emap.get("typeField")
        type_value = emap.get("typeValue")
        props_meta = emap.get("properties", {}) if isinstance(emap.get("properties"), dict) else {}
        meta = props_meta.get(prop, {}) if isinstance(props_meta, dict) else {}
        field_name = str(meta["field"]) if isinstance(meta, dict) and meta.get("field") else prop

        if self._should_skip_collection(collection, field_name):
            return None

        # WP-S3: this probe computes LEVENSHTEIN_DISTANCE per row. If the field
        # isn't backed by an inverted/ArangoSearch index, that's a full scan —
        # record an advisory so the UI can offer one-click index creation.
        self._maybe_advise_index(collection, field_name)

        # WP-S2 perf: scan the physical collection ONCE per (collection, field,
        # mention), bucketed by type-discriminator, then pick this label's
        # bucket. Many LABEL-style entities share a collection, so this turns N
        # full scans into one and keeps resolution inside the time budget.
        bucket = self._scan_collection_field(collection, field_name, type_field, mention)
        if not bucket:
            return None
        if type_field and type_value:
            hit = bucket.get(str(type_value))
            if hit is not None:
                return hit
        # No-discriminator collections (and the unit-test mock, whose rows carry
        # no type value) collapse to a single ``""`` bucket that applies to any
        # label.
        return bucket.get("")

    def _scan_collection_field(
        self,
        collection: str,
        field_name: str,
        type_field: str | None,
        mention: str,
    ) -> dict[str, tuple[str, float]]:
        """Scan ``collection`` once for ``field_name`` ≈ ``mention``.

        Returns the best ``(value, score)`` per type-discriminator value (keyed
        by the ``type_field`` value, or ``""`` for collections without a
        discriminator). Cached per ``(collection, field, mention)`` so every
        label sharing a physical collection costs a single scan.
        """
        if self.db is None:
            return {}
        cache_key = (collection, field_name, mention)
        cached = self._scan_cache.get(cache_key)
        if cached is not None:
            return cached

        type_return = "d[@type_field]" if type_field else "null"
        length_filter = (
            "  FILTER LENGTH(d[@field]) <= @max_value_length\n" if self.max_value_length > 0 else ""
        )
        base_bind: dict[str, Any] = {
            "@c": collection,
            "field": field_name,
            "m": mention,
            "k": _SCAN_TOPK,
        }
        if self.max_value_length > 0:
            base_bind["max_value_length"] = self.max_value_length
        if type_field:
            base_bind["type_field"] = type_field

        # Pass 1 — cheap case-insensitive EXACT equality. No CONTAINS/Levenshtein
        # per row, so even a full scan of a multi-million-row collection stays
        # well inside the probe timeout. This resolves the common ticker/symbol/
        # exact-name case (e.g. "CINF" → "cinf") and lets _resolve_single
        # early-return before it ever probes unrelated collections.
        exact_aql = (
            f"FOR d IN @@c\n"
            f"  FILTER HAS(d, @field) AND IS_STRING(d[@field])\n"
            f"{length_filter}"
            f"  FILTER LOWER(d[@field]) == LOWER(@m)\n"
            f"  LIMIT @k\n"
            f"  RETURN {{t: {type_return}, value: d[@field], score: 1.0}}"
        )
        bucket = self._run_scan(exact_aql, dict(base_bind), collection, field_name, mention)
        if bucket:
            self._scan_cache[cache_key] = bucket
            return bucket

        # Pass 2 — fuzzy fallback (contains / reverse-contains / Levenshtein),
        # only when no exact hit. Length-gate the O(len²) edit distance: a row
        # can only clear ``fuzzy_threshold`` when its length is within these
        # bounds of the mention (length difference ≤ edit distance), so the
        # distance is computed only for length-plausible rows. Never prunes a
        # true match.
        lm_len = len(mention)
        if self.fuzzy_threshold > 0:
            lv_min = max(1, int(lm_len * self.fuzzy_threshold))
            lv_max = int(lm_len / self.fuzzy_threshold) + 1
        else:
            lv_min, lv_max = 1, 10**9
        fuzzy_aql = (
            f"FOR d IN @@c\n"
            f"  FILTER HAS(d, @field) AND IS_STRING(d[@field])\n"
            f"{length_filter}"
            f"  LET lv = LOWER(d[@field])\n"
            f"  LET lm = LOWER(@m)\n"
            f"  LET contains = CONTAINS(lv, lm) ? 0.85 : 0.0\n"
            f"  LET reverse = CONTAINS(lm, lv) ? 0.7 : 0.0\n"
            f"  LET maxlen = LENGTH(lv) > LENGTH(lm) ? LENGTH(lv) : LENGTH(lm)\n"
            f"  LET fuzzy_raw = (maxlen > 0 AND LENGTH(lv) >= @lv_min "
            f"AND LENGTH(lv) <= @lv_max) "
            f"? 1.0 - (LEVENSHTEIN_DISTANCE(lv, lm) * 1.0 / maxlen) : 0.0\n"
            f"  LET fuzzy = fuzzy_raw >= @fuzzy_threshold ? fuzzy_raw * 0.9 : 0.0\n"
            f"  LET score = MAX([contains, reverse, fuzzy])\n"
            f"  FILTER score > 0\n"
            f"  SORT score DESC\n"
            f"  LIMIT @k\n"
            f"  RETURN {{t: {type_return}, value: d[@field], score: score}}"
        )
        fuzzy_bind = dict(base_bind)
        fuzzy_bind.update({"fuzzy_threshold": self.fuzzy_threshold, "lv_min": lv_min, "lv_max": lv_max})
        bucket = self._run_scan(fuzzy_aql, fuzzy_bind, collection, field_name, mention)
        if not bucket:
            bucket = self._scan_words(base_bind, length_filter, type_return, collection, field_name, mention)
        self._scan_cache[cache_key] = bucket
        return bucket

    def _scan_words(
        self,
        base_bind: dict[str, Any],
        length_filter: str,
        type_return: str,
        collection: str,
        field_name: str,
        mention: str,
    ) -> dict[str, tuple[str, float]]:
        """Pass 3 — a typo in one word of a longer value ("Matrx" → "The Matrix").

        Pass 2 compares the mention with the whole value, so a value holding
        words the mention lacks is too long to clear the threshold. This pass
        compares the mention with each run of as many words in the value
        instead, and keeps the best. It runs only when pass 2 matched nothing,
        so a mention that resolved before resolves the same, at the same cost.
        Ties go to the shortest value: "The Matrix" over "The Matrix Reloaded".
        """
        if self.word_fuzzy_threshold <= 0:
            return {}
        words = re.findall(r"\w+", mention.lower())
        if not words:
            return {}
        phrase = " ".join(words)
        threshold = self.word_fuzzy_threshold
        word_aql = (
            f"FOR d IN @@c\n"
            f"  FILTER HAS(d, @field) AND IS_STRING(d[@field])\n"
            f"{length_filter}"
            f"  LET words = REMOVE_VALUE(REGEX_SPLIT(LOWER(d[@field]), @word_split), '')\n"
            f"  FILTER LENGTH(words) >= @n\n"
            f"  LET sim = MAX(\n"
            f"    FOR i IN 0..(LENGTH(words) - @n)\n"
            f"      LET part = CONCAT_SEPARATOR(' ', SLICE(words, i, @n))\n"
            # The same length gate as pass 2: a run can only clear the
            # threshold when its length is within these bounds of the phrase.
            f"      FILTER LENGTH(part) >= @w_min AND LENGTH(part) <= @w_max\n"
            f"      RETURN 1.0 - LEVENSHTEIN_DISTANCE(part, @phrase) * 1.0 / MAX([LENGTH(part), @p_len])\n"
            f"  )\n"
            f"  FILTER sim >= @word_threshold\n"
            f"  SORT sim DESC, LENGTH(d[@field]) ASC\n"
            f"  LIMIT @k\n"
            f"  RETURN {{t: {type_return}, value: d[@field], score: sim * @word_weight}}"
        )
        # The phrase replaces the raw mention (``@m``): ArangoDB refuses a bind
        # parameter the query does not use (ERR 1552).
        word_bind = {key: value for key, value in base_bind.items() if key != "m"}
        word_bind.update(
            {
                "word_split": _WORD_SPLIT,
                "n": len(words),
                "phrase": phrase,
                "p_len": len(phrase),
                "w_min": max(1, int(len(phrase) * threshold)),
                "w_max": int(len(phrase) / threshold) + 1,
                "word_threshold": threshold,
                "word_weight": _WORD_FUZZY_WEIGHT,
            }
        )
        return self._run_scan(word_aql, word_bind, collection, field_name, mention)

    def _run_scan(
        self,
        aql: str,
        bind_vars: dict[str, Any],
        collection: str,
        field_name: str,
        mention: str,
    ) -> dict[str, tuple[str, float]]:
        """Execute one scan query and group rows into a best-per-type bucket."""
        exec_kwargs: dict[str, Any] = {"bind_vars": bind_vars}
        if self.probe_timeout > 0:
            exec_kwargs["max_runtime"] = self.probe_timeout
        try:
            rows = list(self.db.aql.execute(aql, **exec_kwargs))  # type: ignore[union-attr]
        except Exception as exc:
            logger.info(
                "EntityResolver scan failed for %s.%s ~= %r: %s",
                collection,
                field_name,
                mention,
                exc,
            )
            return {}
        bucket: dict[str, tuple[str, float]] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            value = row.get("value")
            if not isinstance(value, str):
                continue
            try:
                score_f = float(row["score"])
            except (KeyError, TypeError, ValueError):
                continue
            t = row.get("t")
            key = str(t) if t is not None else ""
            cur = bucket.get(key)
            if cur is None or score_f > cur[1]:
                bucket[key] = (value, score_f)
        return bucket

    def format_prompt_section(self, resolved: list[ResolvedEntity]) -> list[str]:
        """Render resolved entities as individual bullet strings.

        The returned list is fed directly into
        :class:`~arango_cypher.nl2cypher.PromptBuilder.resolved_entities`,
        which wraps them in the ``## Resolved entities`` header.  Keeping
        the section header owned by :class:`PromptBuilder` ensures the
        schema-first ordering required by WP-25.4 prompt caching.
        """
        out: list[str] = []
        for r in resolved:
            if r.question_labels:
                asked = ", ".join(r.question_labels)
                out.append(
                    f'"{r.mention}" → "{r.value}" (similarity {r.score:.2f}) — VALUE ONLY: '
                    f"the closest stored value is in {r.label}.{r.property}, but the question "
                    f"asks about {asked}. Keep the labels the question asks about and use "
                    f'"{r.value}" as the value; do not switch to {r.label}.'
                )
                continue
            line = f'"{r.mention}" → {r.label}.{r.property} = "{r.value}" (similarity {r.score:.2f})'
            if r.alt_labels:
                all_labels = ", ".join((r.label, *r.alt_labels))
                line += (
                    f" — this value exists under MULTIPLE labels ({all_labels}), "
                    f"so do NOT pin a single label for it; anchor WITHOUT a label "
                    f"using just the property filter, e.g. ({r.property[:1]} "
                    f'{{{r.property}: "{r.value}"}}), so the match works whichever '
                    f"label actually carries the relationship"
                )
            out.append(line)
        return out


@dataclass
class _NullResolver:
    """A zero-cost resolver used when no DB is configured.

    Kept as a concrete class (instead of ``None``) so call sites can
    unconditionally invoke ``.resolve(q)`` without branching.  The
    NL→Cypher core code still honours the ``use_entity_resolution`` flag
    for bit-identity — this is just a convenience.
    """

    entities: list[ResolvedEntity] = field(default_factory=list)

    def resolve(self, question: str) -> list[ResolvedEntity]:
        return []

    def format_prompt_section(self, resolved: list[ResolvedEntity]) -> list[str]:
        return []
