"""AEE Agent in Multiple search (2026-12-02, the user's choices: rules need an admin's approval; memory per client
first; no AI). No AI is used: the item list, what people chose before, and approved rules.

extract(): the part number inside each pasted line ("Bushing KM-YN12B02403P1-A SK220"), in this order:
  1. memory: the text this client (else any client, when it was only ever one SKU) wrote before for one of our
     products - found at once;
  2. a word that IS in our item list (part no., the part before ".MAKE", REPL. NO., with / without VOE); the most
     part-number-like wins; a machine model (SK220) only when the line has nothing else;
  3. an APPROVED rule: without a prefix / suffix the word is in our item list - found;
  4. "near": our part no. inside the word with up to 4 extra characters in front / at the end - only offered
     ("did you mean": a person checks and chooses).
learn(): called with the products people chose (Send from Multiple search / a document, quotation save, linking a
no-SKU line). The text is remembered for this client; a prefix / suffix around our part no. is an example for a rule.
After RULE_EXAMPLES different examples the rule waits for an admin's approval; only approved rules are used."""
from __future__ import annotations

import re
from typing import Any

from app.dashboard import party_key
from app.pdf_reader import _SPLIT, _WORD_DASH, Catalog

RULE_EXAMPLES = 3       # different part numbers with the same prefix / suffix before a rule is offered
MAX_AFFIX = 5           # longer than this in front / at the end: another number, not a prefix / suffix
NEAR_STRIP = 4
MIN_CORE = 5
MODEL = re.compile(r"^[A-Z]{1,3}-?\d{2,4}[A-Z]{0,4}$", re.I)       # SK220, SK-220, PC200LC: machine models
SIZE = re.compile(r"^M?\d+(\.\d+)?\s*[X*]\s*\d", re.I)              # M20X70, 80X95X60


class AeeError(ValueError):
    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code


def _k(v: Any) -> str:
    return re.sub(r"[^0-9A-Z]", "", str(v or "").upper())


def _digits(s: str) -> int:
    return sum(c.isdigit() for c in s)


def _tokens(text: str) -> list[str]:
    """The words of a line as written ("CLI-XYZ-77" stays whole); "ROLLER-14743649" also as "14743649"."""
    out = []
    for tok in _SPLIT.split(text or ""):
        tok = tok.strip(":*#'\".-")
        if not tok:
            continue
        out.append(tok)
        m = _WORD_DASH.match(tok)
        if m and any(c.isdigit() for c in m.group(1)):
            out.append(m.group(1))
    return out


def _partlike(tok: str) -> bool:
    k = _k(tok)
    return len(k) >= 6 and _digits(k) >= 3 and not MODEL.match(tok) and not SIZE.match(tok)


def _score(tok: str) -> tuple:
    n = _k(tok)
    return (0 if MODEL.match(tok) else 1 if SIZE.match(tok) else 2, _digits(n), len(n))


def _rules(conn, status: str = "approved") -> tuple[list[str], list[str]]:
    rows = conn.execute("SELECT kind, value FROM aee_rules WHERE status = %s", (status,)).fetchall()
    return [r["value"] for r in rows if r["kind"] == "prefix"], [r["value"] for r in rows if r["kind"] == "suffix"]


def _strips(norm: str, prefixes: list[str], suffixes: list[str]) -> list[tuple[str, str, str]]:
    out = []
    for p in [""] + prefixes:
        if p and not norm.startswith(p):
            continue
        rest = norm[len(p):]
        for s in [""] + suffixes:
            if s and not rest.endswith(s):
                continue
            core = rest[:len(rest) - len(s)] if s else rest
            if (p or s) and len(core) >= MIN_CORE and _digits(core) >= 3:
                out.append((core, p, s))
    return out


def _near(norm: str, cat: Catalog) -> list[tuple[str, str, str, str]]:
    hits, n = [], len(norm)
    for i in range(NEAR_STRIP + 1):
        for j in range(NEAR_STRIP + 1):
            core = norm[i:n - j]
            pn = cat.find(core) if (i or j) and len(core) >= 6 and _digits(core) >= 3 else None
            if pn:
                hits.append((core, norm[:i], norm[n - j:] if j else "", pn))
    return hits


def extract(conn, party: str, texts: list[str]) -> list[dict[str, Any]]:
    """Read-only. For each line: {} (nothing found: the page searches it as typed) or
    {"part": the word as written, "query": what to search, "via": memory|list|rule|near, ...}."""
    from app.quotation import client_part_skus
    cat = Catalog.load(conn)
    conn.commit()
    pre, suf = _rules(conn)
    toks_per = [[t for t in _tokens(x or "") if _k(t)] for x in texts]
    keys = sorted({t for ts in toks_per for t in ts if _digits(_k(t))} | {" ".join((x or "").split()) for x in texts if (x or "").strip()})
    mem = client_part_skus(conn, party, keys) if keys else {}
    out: list[dict[str, Any]] = []
    for text, toks in zip(texts, toks_per):
        whole = " ".join((text or "").split())
        r: dict[str, Any] = {}
        for key in [t for t in toks if _digits(_k(t))] + ([whole] if whole else []):
            m = mem.get(key)
            if not m:
                continue
            if key != whole and (MODEL.match(key) or SIZE.match(key)):
                continue            # "M20X70", "SK220" alone in a longer line: too general to remember
            if not m["this_client"] and cat.find(key):
                continue            # our own part no. (maybe several makes): another client's make is not this one's choice
            r = {"part": key, "query": m["sku"], "sku": m["sku"], "via": "memory", "this_client": m["this_client"]}
            break
        if not r:
            hits = [t for t in toks if cat.find(t)]
            if hits:
                best = max(hits, key=_score)
                general = MODEL.match(best) or SIZE.match(best)
                other = [t for t in toks if t != best and _partlike(t)]
                # a model / a size of our list only when the line has nothing else: the client's own number wins
                if not (MODEL.match(best) and len(toks) > 1) and not (general and other):
                    r = {"part": best, "query": best, "via": "list"}
        if not r:
            for t in sorted(toks, key=_score, reverse=True):
                k = _k(t)
                if MODEL.match(t) or _digits(k) < 3 or len(k) < MIN_CORE:
                    continue
                for core, p, s in _strips(k, pre, suf):
                    pn = cat.find(core)            # our part no. as written in the item list
                    if pn:
                        r = {"part": t, "query": pn, "via": "rule", "prefix": p, "suffix": s}
                        break
                if r:
                    break
                near = _near(k, cat)
                if near:
                    core, p, s, pn = max(near, key=lambda h: len(h[0]))
                    r = {"part": t, "query": pn, "via": "near", "prefix": p, "suffix": s}
                    break
        out.append(r)
    return out


def learn(conn, party: str, pairs: list[dict[str, Any]], user: str = "", memory: bool = True) -> dict[str, int]:
    """pairs: [{"alias": the text as the client wrote it, "sku": the product a person chose}]. Text written exactly
    as in our item list teaches nothing. Safe to call again with the same pairs (examples are counted once)."""
    from app.search import split_replacements
    pk, pname = party_key(party or ""), " ".join(str(party or "").split())[:200]
    skus = sorted({str(p.get("sku") or "").strip().upper() for p in pairs if p.get("sku")})
    if not skus:
        return {"remembered": 0, "examples": 0}
    prods = {r["sku"]: r for r in conn.execute(
        """SELECT DISTINCT ON (upper(sku)) upper(sku) AS sku, part_number, extra->>'REPL. NO.' AS repl FROM products
           WHERE is_active AND upper(sku) = ANY(%s) ORDER BY upper(sku), id DESC""", (skus,)).fetchall()}
    done, examples = 0, 0
    with conn.transaction():
        for p in pairs:
            alias = " ".join(str(p.get("alias") or "").split())[:120]
            sku = str(p.get("sku") or "").strip().upper()
            prod, an = prods.get(sku), _k(alias)
            if not prod or len(an) < 3:
                continue
            pn = prod["part_number"] or ""
            ours = {_k(pn), _k(pn.split(".")[0]), _k(sku)} | {_k(x) for x in split_replacements(prod["repl"])}
            ours.discard("")
            if an in ours:
                continue
            if memory:
                conn.execute("""INSERT INTO part_aliases (party_key, party, alias_norm, alias, sku, first_by, last_by)
                                VALUES (%s, %s, %s, %s, %s, %s, %s)
                                ON CONFLICT (party_key, alias_norm, sku) DO UPDATE SET times = part_aliases.times + 1,
                                    alias = EXCLUDED.alias, party = EXCLUDED.party, last_by = EXCLUDED.last_by, updated_at = now()""",
                             (pk, pname, an, alias, sku, user, user))
                done += 1
            for core in sorted(ours, key=len, reverse=True):         # our part no. inside it: what is around it
                if len(core) < MIN_CORE or core not in an:
                    continue
                i = an.find(core)
                before, after = an[:i], an[i + len(core):]
                if len(before) > MAX_AFFIX or len(after) > MAX_AFFIX:
                    break
                for kind, v in (("prefix", before), ("suffix", after)):
                    if not v:
                        continue
                    rid = conn.execute("""INSERT INTO aee_rules (kind, value) VALUES (%s, %s)
                                          ON CONFLICT (kind, value) DO UPDATE SET kind = EXCLUDED.kind RETURNING id""",
                                       (kind, v)).fetchone()["id"]
                    examples += conn.execute("""INSERT INTO aee_rule_examples (rule_id, alias_norm, alias, party, part_number, sku)
                                                VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                                             (rid, an, alias, pname, pn, sku)).rowcount
                break
    return {"remembered": done, "examples": examples}


def _rule_label(kind: str, value: str) -> str:
    return f'"{value}" in front' if kind == "prefix" else f'"{value}" at the end'


def learning(conn, alias_q: str = "", limit: int = 300) -> dict[str, Any]:
    rows = conn.execute("""SELECT r.id, r.kind, r.value, r.status, r.decided_by, r.decided_at, count(e.alias_norm) AS n,
                                  coalesce(json_agg(json_build_object('alias', e.alias, 'part', e.part_number, 'sku', e.sku, 'party', e.party)
                                           ORDER BY e.at DESC) FILTER (WHERE e.alias_norm IS NOT NULL), '[]') AS ex
                           FROM aee_rules r LEFT JOIN aee_rule_examples e ON e.rule_id = r.id
                           GROUP BY r.id ORDER BY count(e.alias_norm) DESC, r.id""").fetchall()
    like = f"%{alias_q.strip()}%"
    aliases = conn.execute("""SELECT party_key, party, alias_norm, alias, sku, times, last_by, updated_at FROM part_aliases
                              WHERE %s = '' OR alias ILIKE %s OR party ILIKE %s OR sku ILIKE %s
                              ORDER BY updated_at DESC LIMIT %s""", (alias_q.strip(), like, like, like, limit)).fetchall()
    total = conn.execute("SELECT count(*) AS n FROM part_aliases").fetchone()["n"]
    conn.commit()

    def rule(r):
        return {"id": r["id"], "kind": r["kind"], "value": r["value"], "label": _rule_label(r["kind"], r["value"]), "status": r["status"],
                "examples": r["n"], "shown": r["ex"][:5], "decided_by": r["decided_by"],
                "decided_at": r["decided_at"].astimezone().isoformat() if r["decided_at"] else None}
    rules = [rule(r) for r in rows]
    return {"need": RULE_EXAMPLES,
            "waiting": [r for r in rules if r["status"] == "learning" and r["examples"] >= RULE_EXAMPLES],
            "learning": [r for r in rules if r["status"] == "learning" and r["examples"] < RULE_EXAMPLES],
            "approved": [r for r in rules if r["status"] == "approved"],
            "rejected": [r for r in rules if r["status"] == "rejected"],
            "aliases": [{"party_key": a["party_key"], "party": a["party"] or ("(no client)" if not a["party_key"] else a["party_key"]),
                         "alias_norm": a["alias_norm"], "alias": a["alias"], "sku": a["sku"], "times": a["times"], "by": a["last_by"],
                         "at": a["updated_at"].astimezone().isoformat()} for a in aliases],
            "aliases_total": total}


def waiting_count(conn) -> int:
    n = conn.execute("""SELECT count(*) AS n FROM aee_rules r WHERE status = 'learning'
                        AND (SELECT count(*) FROM aee_rule_examples e WHERE e.rule_id = r.id) >= %s""", (RULE_EXAMPLES,)).fetchone()["n"]
    conn.commit()
    return n


def decide(conn, rule_id: int, approve: bool, user: str) -> dict[str, Any]:
    """Admin: approve a rule (used from now on) / reject it (never offered again; an approved one stops being used)."""
    r = conn.execute("""SELECT r.*, (SELECT count(*) FROM aee_rule_examples e WHERE e.rule_id = r.id) AS n
                        FROM aee_rules r WHERE id = %s""", (rule_id,)).fetchone()
    conn.commit()
    if not r:
        raise AeeError("No such rule.", 404)
    if approve and r["n"] < RULE_EXAMPLES:
        raise AeeError(f"{_rule_label(r['kind'], r['value'])} has {r['n']} example(s): it can be approved after {RULE_EXAMPLES}.", 409)
    with conn.transaction():
        conn.execute("UPDATE aee_rules SET status = %s, decided_by = %s, decided_at = now() WHERE id = %s",
                     ("approved" if approve else "rejected", user, rule_id))
    return {"status": "ok", "rule": _rule_label(r["kind"], r["value"]), "now": "approved" if approve else "rejected"}


def forget(conn, party_key_: str, alias_norm: str, sku: str) -> dict[str, Any]:
    """Admin: a remembered text that was wrong."""
    with conn.transaction():
        n = conn.execute("DELETE FROM part_aliases WHERE party_key = %s AND alias_norm = %s AND upper(sku) = upper(%s)",
                         (party_key_, alias_norm, sku)).rowcount
    if not n:
        raise AeeError("Already forgotten.", 404)
    return {"status": "ok"}
