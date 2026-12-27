// Splits a Cypher query into its clauses for the clause outline: each clause's
// keyword, the 1-based line it starts on, its offset, and the variables it names.
// A light lexical scan, not a parse: quoted strings are skipped, and keywords and
// function names are not reported as variables.

export interface ClauseEntry {
  type: string;
  variables: string[];
  line: number;
  offset: number;
}

const CLAUSE_RE =
  /\b(MATCH|OPTIONAL\s+MATCH|WHERE|WITH|RETURN|ORDER\s+BY|LIMIT|SKIP|UNWIND|UNION|CREATE|SET|DELETE|DETACH\s+DELETE|MERGE|FOREACH|REMOVE|CALL)\b/gi;

const VAR_RE = /\b([a-zA-Z_]\w*)\s*(?=[:)\],.\s{])/g;

const RESERVED = new Set([
  "match", "optional", "where", "with", "return", "order", "by", "limit",
  "skip", "unwind", "union", "create", "set", "delete", "detach", "merge",
  "foreach", "remove", "call", "yield", "as", "and", "or", "not", "in",
  "starts", "ends", "contains", "is", "null", "true", "false", "case",
  "when", "then", "else", "end", "asc", "desc", "ascending", "descending",
  "distinct", "all", "any", "none", "single", "exists", "count", "sum",
  "avg", "min", "max", "collect", "on", "shortestpath", "allshortestpaths",
  "node", "relationship",
]);

function extractVariables(segment: string): string[] {
  const vars = new Set<string>();
  const stripped = segment.replace(/'[^']*'|"[^"]*"/g, "");
  let m: RegExpExecArray | null;
  const re = new RegExp(VAR_RE.source, "g");
  while ((m = re.exec(stripped)) !== null) {
    const name = m[1];
    if (!RESERVED.has(name.toLowerCase()) && !/^\d/.test(name)) {
      vars.add(name);
    }
  }
  return Array.from(vars);
}

export function parseClauses(cypher: string): ClauseEntry[] {
  const entries: ClauseEntry[] = [];
  const re = new RegExp(CLAUSE_RE.source, "gi");
  let m: RegExpExecArray | null;
  const matchPositions: { type: string; offset: number }[] = [];

  while ((m = re.exec(cypher)) !== null) {
    matchPositions.push({
      type: m[0].replace(/\s+/g, " ").toUpperCase(),
      offset: m.index,
    });
  }

  for (let i = 0; i < matchPositions.length; i++) {
    const { type, offset } = matchPositions[i];
    const nextOffset = i + 1 < matchPositions.length ? matchPositions[i + 1].offset : cypher.length;
    const segment = cypher.slice(offset, nextOffset);
    const line = cypher.slice(0, offset).split("\n").length;
    entries.push({
      type,
      variables: extractVariables(segment),
      line,
      offset,
    });
  }

  return entries;
}
