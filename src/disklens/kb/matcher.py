"""Match knowledge-base rules against a snapshot (contract: docs/architecture.md §4.6).

Flow for :func:`match_rules`:

1. Expand ``%VAR%`` placeholders in every rule pattern and ``glob.glob`` it
   (non-recursive).  Each existing match is converted to a ``rel_path``
   relative to the snapshot root (matches outside the snapshot are skipped).
2. For every distinct ``(rule_id, root_rel_path)`` run one SQL aggregate over
   the entries subtree.  ``bytes`` sums the **file** rows' ``charge_bytes``
   only: directory rows already carry their subtree total (architecture §3),
   so adding them would double count.  ``file_count`` counts file rows.
3. Nested de-duplication: claims whose ``root_rel_path`` is a strict
   ancestor of another claim lose the bytes/file_count of their nearest
   claimed descendants; equal paths keep only the first claim (collection
   order: rule order -> pattern order -> sorted glob matches).
4. Persist with ``store.replace_claims`` and return claims sorted by bytes
   descending.
"""
from __future__ import annotations

import glob
import os
from typing import Any, Mapping

from ..core.models import Claim, Rule


def _to_rel(path: str, root: str) -> str | None:
    """Convert an absolute path to a snapshot-relative ``/`` path, or None."""
    try:
        rel = os.path.relpath(os.path.abspath(path), root)
    except ValueError:
        # Different drive / mount on Windows -> not inside the snapshot.
        return None
    rel = rel.replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    rel = rel.rstrip("/")
    if rel in ("", "."):
        return None
    if rel == ".." or rel.startswith("../"):
        return None
    return rel


def _subtree_stats(store: Any, snapshot_id: int, rel: str) -> tuple[int, int]:
    """(bytes, file_count) for the subtree rooted at ``rel``.

    Only file rows contribute ``charge_bytes`` (directory charge_bytes is the
    subtree total already).  ``file_count`` matches the contract:
    ``COUNT(is_dir=0)`` over the subtree.

    Use two index lookups on ``(snapshot_id, rel_path)`` instead of
    ``substr(rel_path, 1, n) = prefix``: on a whole-volume snapshot (millions
    of rows) the function predicate forced a full scan per claim (measured
    25 s each on a 3.07M-row E: snapshot).  Keep the exact row and the
    descendant range as separate statements: an ``OR`` made SQLite fall back
    to ``idx_entries_snap_charge(snapshot_id)`` with no rel_path bound.
    ``prefix`` is ``rel + "/"``; ``rel + "0"`` is an exclusive upper bound
    because every string starting with ``rel + "/"`` sorts before it
    ("/" < "0").  Measured 0.05 s for a 49k-file subtree after the change.
    """
    prefix = rel + "/"
    upper = rel + "0"
    conn = store.conn
    exact = conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN is_dir=0 THEN charge_bytes ELSE 0 END),0) AS b, "
        "COALESCE(SUM(CASE WHEN is_dir=0 THEN 1 ELSE 0 END),0) AS c "
        "FROM entries WHERE snapshot_id=? AND rel_path=?",
        (snapshot_id, rel),
    ).fetchone()
    descendants = conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN is_dir=0 THEN charge_bytes ELSE 0 END),0) AS b, "
        "COALESCE(SUM(CASE WHEN is_dir=0 THEN 1 ELSE 0 END),0) AS c "
        "FROM entries WHERE snapshot_id=? AND rel_path>=? AND rel_path<?",
        (snapshot_id, prefix, upper),
    ).fetchone()
    bytes_total = (int(exact[0] or 0) if exact else 0) + (
        int(descendants[0] or 0) if descendants else 0
    )
    count_total = (int(exact[1] or 0) if exact else 0) + (
        int(descendants[1] or 0) if descendants else 0
    )
    return bytes_total, count_total


def _ancestor_prefixes(rel: str):
    """Yield every proper ancestor path of ``rel``, nearest first."""
    idx = rel.rfind("/")
    while idx > 0:
        yield rel[:idx]
        idx = rel[:idx].rfind("/")


def _dedupe_nested(claims: list[Claim]) -> list[Claim]:
    """Remove double counting between ancestor and descendant claims.

    * Equal ``root_rel_path`` (across different rules): keep only the first
      claim in collection order, drop later ones.
    * Strict ancestor: subtract from the ancestor the raw bytes/file_count of
      each of its *nearest* claimed descendants.  With A ⊃ B ⊃ C this yields
      A = T_A - T_B, B = T_B - T_C, C = T_C, so the sum equals T_A (no byte
      is counted twice and none is lost).
    * Claims whose remaining bytes are <= 0 are dropped.
    """
    # ---- equal paths: keep first in collection order -----------------------
    owner: dict[str, Claim] = {}
    kept: list[Claim] = []
    for claim in claims:
        if claim.root_rel_path in owner:
            continue
        owner[claim.root_rel_path] = claim
        kept.append(claim)

    # ---- strict ancestors: subtract nearest claimed descendants' raw values
    raw_bytes = {id(c): c.bytes for c in kept}
    raw_count = {id(c): c.file_count for c in kept}
    final_bytes = dict(raw_bytes)
    final_count = dict(raw_count)

    for child in kept:
        parent_path = None
        for prefix in _ancestor_prefixes(child.root_rel_path):
            if prefix in owner:
                parent_path = prefix
                break
        if parent_path is None:
            continue
        parent = owner[parent_path]
        final_bytes[id(parent)] -= raw_bytes[id(child)]
        final_count[id(parent)] -= raw_count[id(child)]

    result: list[Claim] = []
    for claim in kept:
        value = final_bytes[id(claim)]
        if value <= 0:
            continue
        claim.bytes = value
        claim.file_count = max(0, final_count[id(claim)])
        result.append(claim)
    return result


def match_rules(store: Any, snapshot_id: int, rules: list[Rule]) -> list[Claim]:
    """Match ``rules`` against snapshot ``snapshot_id`` and persist the claims.

    Raises :class:`ValueError` when the snapshot does not exist.  Always calls
    ``store.replace_claims(snapshot_id, claims)`` (even when no claim matched,
    so stale claims from a previous run are cleared).  Returns the final
    claims sorted by bytes descending.
    """
    snapshot = store.get_snapshot(snapshot_id)
    if snapshot is None:
        raise ValueError(f"snapshot not found: {snapshot_id}")
    if not isinstance(snapshot, Mapping) or "root_path" not in snapshot:
        raise ValueError(f"snapshot {snapshot_id} has no root_path")
    root = str(snapshot["root_path"])

    raw_claims: list[Claim] = []
    seen: set[tuple[str, str]] = set()

    for rule in rules:
        for pattern in rule.patterns:
            expanded = os.path.expandvars(pattern)
            if not os.path.isabs(expanded):
                # An unexpanded variable or a relative pattern cannot be
                # matched safely against the snapshot root.
                continue
            try:
                matches = glob.glob(expanded, recursive=False)
            except (OSError, ValueError):
                continue
            for matched in sorted(matches):
                if not os.path.exists(matched):
                    continue
                rel = _to_rel(matched, root)
                if rel is None:
                    continue
                key = (rule.id, rel)
                if key in seen:
                    continue
                byte_count, file_count = _subtree_stats(store, snapshot_id, rel)
                if byte_count <= 0:
                    continue
                seen.add(key)
                raw_claims.append(
                    Claim(
                        rule_id=rule.id,
                        title=rule.title,
                        software_id=rule.software_id,
                        software_name=rule.software_name,
                        resource_type=rule.resource_type,
                        root_rel_path=rel,
                        bytes=byte_count,
                        file_count=file_count,
                        risk=rule.risk,
                        confidence=rule.confidence,
                    )
                )

    claims = _dedupe_nested(raw_claims)
    claims.sort(key=lambda c: (-c.bytes, c.rule_id, c.root_rel_path))
    store.replace_claims(snapshot_id, claims)
    return claims


# --------------------------------------------------------------------------- summary
def _field(obj: Any, name: str, default: Any = None) -> Any:
    """Read ``name`` from a Claim (attribute) or a stored claim dict (key)."""
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def software_summary(claims: list[Claim], rules_by_id: dict[str, Rule]) -> list[dict]:
    """Group claims by ``software_id`` and total their bytes.

    ``rules_by_id`` is used as a fallback for display fields when a claim
    (e.g. a row read back from SQLite) lacks them.  Returns
    ``[{software_id, software_name, total_bytes, resources: [{rule_id, title,
    resource_type, bytes, file_count, risk, root_rel_path, confidence}]}]``
    sorted by ``total_bytes`` descending.
    """
    groups: dict[str, dict] = {}
    for claim in claims:
        rule_id = _field(claim, "rule_id") or ""
        rule = (rules_by_id or {}).get(rule_id)

        def pick(name: str, fallback: Any = "") -> Any:
            value = _field(claim, name)
            if (value is None or value == "") and rule is not None:
                value = getattr(rule, name, None)
            return fallback if value is None else value

        software_id = pick("software_id") or rule_id
        software_name = pick("software_name") or software_id
        resource = {
            "rule_id": rule_id,
            "title": pick("title"),
            "resource_type": pick("resource_type"),
            "bytes": int(_field(claim, "bytes", 0) or 0),
            "file_count": int(_field(claim, "file_count", 0) or 0),
            "risk": pick("risk"),
            "root_rel_path": str(_field(claim, "root_rel_path") or ""),
            "confidence": pick("confidence") or "high",
        }
        group = groups.get(software_id)
        if group is None:
            group = {
                "software_id": software_id,
                "software_name": software_name,
                "total_bytes": 0,
                "resources": [],
            }
            groups[software_id] = group
        group["total_bytes"] += resource["bytes"]
        group["resources"].append(resource)

    result = list(groups.values())
    for group in result:
        group["resources"].sort(
            key=lambda r: (-r["bytes"], r["rule_id"], r["root_rel_path"])
        )
    result.sort(key=lambda g: (-g["total_bytes"], g["software_name"], g["software_id"]))
    return result
