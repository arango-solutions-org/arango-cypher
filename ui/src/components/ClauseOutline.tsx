import { useEffect, useMemo, useRef, useState } from "react";
import { parseClauses, type ClauseEntry } from "../utils/clauseOutline";

const CLAUSE_COLORS: Record<string, string> = {
  MATCH: "text-blue-400",
  "OPTIONAL MATCH": "text-blue-300",
  WHERE: "text-amber-400",
  WITH: "text-purple-400",
  RETURN: "text-emerald-400",
  "ORDER BY": "text-teal-400",
  LIMIT: "text-gray-400",
  SKIP: "text-gray-400",
  UNWIND: "text-cyan-400",
  UNION: "text-orange-400",
  CREATE: "text-rose-400",
  SET: "text-rose-300",
  DELETE: "text-red-400",
  "DETACH DELETE": "text-red-400",
  MERGE: "text-pink-400",
  FOREACH: "text-violet-400",
  REMOVE: "text-red-300",
  CALL: "text-indigo-300",
};

interface Props {
  cypher: string;
  onJumpToLine?: (line: number) => void;
}

export default function ClauseOutline({ cypher, onJumpToLine }: Props) {
  const [clauses, setClauses] = useState<ClauseEntry[]>([]);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const debouncedCypher = useMemo(() => cypher, [cypher]);

  useEffect(() => {
    if (timerRef.current) clearTimeout(timerRef.current);
    timerRef.current = setTimeout(() => {
      setClauses(parseClauses(debouncedCypher));
    }, 300);
    return () => {
      if (timerRef.current) clearTimeout(timerRef.current);
    };
  }, [debouncedCypher]);

  if (clauses.length === 0) {
    return (
      <div className="p-3 text-xs text-gray-600">
        No clauses detected. Start typing a Cypher query.
      </div>
    );
  }

  return (
    <div className="py-1">
      {clauses.map((c, i) => (
        <button
          key={`${c.type}-${c.line}-${i}`}
          onClick={() => onJumpToLine?.(c.line)}
          className="w-full text-left px-3 py-1.5 hover:bg-gray-800/50 transition-colors group flex items-start gap-2"
        >
          <span
            className={`text-xs font-semibold shrink-0 ${CLAUSE_COLORS[c.type] || "text-gray-400"}`}
          >
            {c.type}
          </span>
          {c.variables.length > 0 && (
            <span className="text-[10px] text-gray-500 font-mono truncate">
              {c.variables.join(", ")}
            </span>
          )}
          <span className="ml-auto text-[10px] text-gray-700 shrink-0 group-hover:text-gray-500">
            L{c.line}
          </span>
        </button>
      ))}
    </div>
  );
}
