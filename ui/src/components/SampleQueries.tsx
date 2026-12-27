import { useCallback, useEffect, useMemo, useState } from "react";
import { getSampleQueries, type MinedExample, type SampleQuery } from "../api/client";

interface Props {
  onSelect: (cypher: string, params?: Record<string, unknown>) => void;
  onClose: () => void;
  // Verified examples mined from the connected database; listed first.
  minedExamples?: MinedExample[];
}

// Category heading for mined examples; sorted ahead of the built-in datasets.
export const MINED_CATEGORY = "From this database";

interface StaticSample {
  name: string;
  cypher: string;
  category: string;
}

const STATIC_SAMPLES: StaticSample[] = [
  { name: "Find all people", cypher: "MATCH (p:Person) RETURN p", category: "Basic" },
  { name: "Friends of friends", cypher: "MATCH (a:Person)-[:KNOWS]->(b)-[:KNOWS]->(c) RETURN DISTINCT c.name", category: "Traversal" },
  { name: "Shortest path", cypher: "MATCH p = shortestPath((a:Person {name: 'Alice'})-[:KNOWS*]->(b:Person {name: 'Bob'})) RETURN p", category: "Path" },
  { name: "Count by label", cypher: "MATCH (n:Movie) RETURN count(n)", category: "Aggregation" },
  { name: "Create person", cypher: "CREATE (p:Person {name: 'Charlie', born: 1970}) RETURN p", category: "Write" },
  { name: "Optional match", cypher: "MATCH (p:Person) OPTIONAL MATCH (p)-[:ACTED_IN]->(m:Movie) RETURN p.name, m.title", category: "Pattern" },
  { name: "List comprehension", cypher: "MATCH (p:Person) RETURN p.name, [x IN p.roles WHERE x STARTS WITH 'Dr' | x] AS doctorRoles", category: "Expression" },
  { name: "Aggregation with grouping", cypher: "MATCH (p:Person)-[:ACTED_IN]->(m:Movie) RETURN m.title, count(p) AS actorCount ORDER BY actorCount DESC LIMIT 5", category: "Aggregation" },
];

// The service's samples for one dataset choice ("" is every dataset).
interface SampleLoad {
  dataset: string;
  queries: SampleQuery[];
  error: string | null;
}

export default function SampleQueries({ onSelect, onClose, minedExamples = [] }: Props) {
  const [filter, setFilter] = useState("");
  const [dataset, setDataset] = useState<string>("");
  const [load, setLoad] = useState<SampleLoad | null>(null);
  // From the every-dataset load, so choosing one dataset keeps the others listed.
  const [datasets, setDatasets] = useState<string[]>([]);
  const loading = load?.dataset !== dataset;

  useEffect(() => {
    let current = true;
    getSampleQueries(dataset || undefined)
      .then((r) => {
        if (!current) return;
        setLoad({ dataset, queries: r.queries, error: null });
        if (!dataset) setDatasets([...new Set(r.queries.map((q) => q.dataset))].sort());
      })
      .catch((err: unknown) => {
        if (!current) return;
        setLoad({ dataset, queries: [], error: err instanceof Error ? err.message : String(err) });
      });
    // A response for a dataset that is no longer chosen is dropped.
    return () => {
      current = false;
    };
  }, [dataset]);

  const apiQueries = useMemo(() => load?.queries ?? [], [load]);

  const allItems = useMemo(() => {
    const items: {
      name: string;
      cypher: string;
      category: string;
      params?: Record<string, unknown>;
      detail?: string;
    }[] = [];
    for (const e of minedExamples) {
      items.push({
        name: e.question,
        cypher: e.cypher,
        category: MINED_CATEGORY,
        params: e.params,
        detail: e.source.name,
      });
    }
    for (const s of STATIC_SAMPLES) {
      items.push(s);
    }
    for (const q of apiQueries) {
      items.push({
        name: q.description,
        cypher: q.cypher,
        category: q.dataset,
      });
    }
    return items;
  }, [apiQueries, minedExamples]);

  const filtered = useMemo(() => {
    const term = filter.toLowerCase();
    return allItems.filter(
      (q) =>
        q.name.toLowerCase().includes(term) ||
        q.cypher.toLowerCase().includes(term) ||
        q.category.toLowerCase().includes(term),
    );
  }, [allItems, filter]);

  const grouped = useMemo(() => {
    const map = new Map<string, typeof filtered>();
    for (const q of filtered) {
      const list = map.get(q.category) ?? [];
      list.push(q);
      map.set(q.category, list);
    }
    return Array.from(map.entries()).sort(([a], [b]) =>
      a === MINED_CATEGORY ? -1 : b === MINED_CATEGORY ? 1 : a.localeCompare(b),
    );
  }, [filtered]);

  const handleSelect = useCallback(
    (cypher: string, params?: Record<string, unknown>) => {
      onSelect(cypher, params);
      onClose();
    },
    [onSelect, onClose],
  );

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60">
      <div className="bg-gray-900 border border-gray-700 rounded-lg shadow-2xl w-[640px] max-h-[80vh] flex flex-col">
        <div className="flex items-center justify-between px-4 py-3 border-b border-gray-800">
          <h2 className="text-sm font-semibold text-gray-50">Sample Queries</h2>
          <button
            onClick={onClose}
            className="text-gray-400 hover:text-gray-200 text-lg leading-none"
          >
            &times;
          </button>
        </div>

        <div className="flex items-center gap-2 px-4 py-2 border-b border-gray-800">
          <input
            type="text"
            placeholder="Search queries..."
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
            className="flex-1 bg-gray-800 text-gray-200 text-xs rounded px-3 py-1.5 border border-gray-700 focus:border-indigo-500 focus:outline-none"
          />
          {datasets.length > 1 && (
            <select
              value={dataset}
              onChange={(e) => setDataset(e.target.value)}
              className="bg-gray-800 text-gray-200 text-xs rounded px-2 py-1.5 border border-gray-700 focus:border-indigo-500 focus:outline-none"
            >
              <option value="">All datasets</option>
              {datasets.map((d) => (
                <option key={d} value={d}>
                  {d}
                </option>
              ))}
            </select>
          )}
        </div>

        {!loading && load?.error && (
          <p role="alert" className="px-4 py-1.5 text-xs text-amber-400 border-b border-gray-800">
            Couldn't load the service's sample queries ({load.error}). The built-in samples are listed.
          </p>
        )}

        <div className="flex-1 overflow-y-auto min-h-0">
          {loading && apiQueries.length === 0 && STATIC_SAMPLES.length === 0 ? (
            <div className="px-4 py-8 text-center text-gray-500 text-xs">
              Loading...
            </div>
          ) : grouped.length === 0 ? (
            <div className="px-4 py-8 text-center text-gray-500 text-xs">
              No queries found
            </div>
          ) : (
            grouped.map(([category, items]) => (
              <div key={category}>
                <div className="px-4 py-1.5 bg-gray-800/40 border-y border-gray-800/50 sticky top-0">
                  <span className="text-[10px] font-semibold text-gray-500 uppercase tracking-wider">
                    {category}
                  </span>
                  <span className="text-[10px] text-gray-600 ml-2">
                    ({items.length})
                  </span>
                </div>
                <ul>
                  {items.map((q, i) => (
                    <li
                      key={`${category}-${i}`}
                      className="px-4 py-2.5 hover:bg-gray-800/60 cursor-pointer transition-colors group"
                      onClick={() => handleSelect(q.cypher, q.params)}
                    >
                      <div className="flex items-center gap-2 mb-1">
                        <span className="text-xs font-medium text-gray-300 group-hover:text-gray-50">
                          {q.name}
                        </span>
                        {q.category === MINED_CATEGORY && (
                          <span
                            className="shrink-0 text-[10px] px-1.5 py-0.5 rounded bg-emerald-900/40 text-emerald-400"
                            title="Returns the same documents as the saved query it was mined from"
                          >
                            verified
                          </span>
                        )}
                      </div>
                      {q.detail && (
                        <div className="text-[10px] text-gray-500 mb-1 truncate">from saved query: {q.detail}</div>
                      )}
                      <code className="text-[11px] text-indigo-400/80 block truncate">
                        {q.cypher}
                      </code>
                    </li>
                  ))}
                </ul>
              </div>
            ))
          )}
        </div>

        <div className="px-4 py-2 border-t border-gray-800 text-right">
          <span className="text-[10px] text-gray-600">
            {filtered.length} of {allItems.length} queries
          </span>
        </div>
      </div>
    </div>
  );
}
