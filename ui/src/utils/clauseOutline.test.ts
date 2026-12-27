import { describe, expect, it } from "vitest";
import { parseClauses } from "./clauseOutline";

describe("parseClauses", () => {
  it("returns nothing for an empty query", () => {
    expect(parseClauses("")).toEqual([]);
  });

  it("lists each clause with its 1-based line and offset", () => {
    const cypher = "MATCH (p:Person)-[r:KNOWS]->(f)\nWHERE p.age > 30\nRETURN f.name, count(r)";
    expect(parseClauses(cypher).map(({ type, line, offset }) => ({ type, line, offset }))).toEqual([
      { type: "MATCH", line: 1, offset: 0 },
      { type: "WHERE", line: 2, offset: 32 },
      { type: "RETURN", line: 3, offset: 49 },
    ]);
  });

  it("reports the variables a clause names, without functions or keywords", () => {
    const [match, where, ret] = parseClauses(
      "MATCH (p:Person)-[r:KNOWS]->(f)\nWHERE p.age > 30\nRETURN f.name, count(r)",
    );
    expect(match.variables).toEqual(expect.arrayContaining(["p", "r", "f"]));
    expect(where.variables).toContain("p");
    expect(ret.variables).toEqual(expect.arrayContaining(["f", "r"]));
    expect(ret.variables).not.toContain("count");
  });

  it("finds a name before each delimiter the scan accepts: : ) ] , . whitespace {", () => {
    const vars = parseClauses("MATCH (a:X), (b), [c], d, e.k, g {k: 1}")[0].variables;
    expect(vars).toEqual(expect.arrayContaining(["a", "b", "c", "d", "e", "g"]));
  });

  it("joins multi-word keywords and skips quoted strings", () => {
    const [, optional] = parseClauses("MATCH (n)\nOPTIONAL   MATCH (n)-[:R]->(m {name: 'quoted value'})\nRETURN m");
    expect(optional.type).toBe("OPTIONAL MATCH");
    expect(optional.variables).toEqual(expect.arrayContaining(["n", "m"]));
    expect(optional.variables).not.toContain("quoted");
    expect(optional.variables).not.toContain("MATCH");
  });
});
