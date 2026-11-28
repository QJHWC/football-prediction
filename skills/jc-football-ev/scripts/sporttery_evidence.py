"""Local evidence identities and point-in-time manifests (standard library only).

No import-time I/O, network, business imports, or implicit timestamps. A hash is
an integrity check, not external attestation that a collector's clock was true.
Only hash_artifact/read_inventory/verify_manifest(allowed_paths=...) read files;
all file reads require caller-provided allowlisted paths. No function writes.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import platform
import re
import stat
from datetime import date, datetime, timezone
from pathlib import Path

MANIFEST_SCHEMA = "sporttery-evidence-manifest/v1"
INVENTORY_SCHEMA = "sporttery-inventory/v1"
TIME_FIELDS = ("data_at", "published_at", "first_seen_at", "fetched_at", "known_at")
REQUIRED_INPUTS = ("plan", "snapshot", "evidence", "annotations")
REQUIRED_VERSIONS = ("code", "model", "rules", "config")
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_MISSING = object()
_DISPLAY_ID = re.compile(r"^(?:周[一二三四五六日天]|星期[一二三四五六日天]|"
                         r"(?:mon|tues?|wed(?:nes)?|thur?s?|fri|sat(?:ur)?|sun)(?:day)?)[\s_-]*\d+$", re.I)


def canonical_hash(value):
    """Hash JSON values without depending on key ordering; reject non-finite data."""
    try:
        encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                             separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("value must be finite JSON") from exc
    return hashlib.sha256(encoded).hexdigest()


def utc_timestamp(value):
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, str):
        try:
            result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("timestamp must be ISO 8601 with explicit timezone") from exc
    else:
        raise ValueError("timestamp must be ISO 8601 with explicit timezone")
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("naive timestamp is not point-in-time evidence")
    return result.astimezone(timezone.utc)


def utc_iso(value):
    return utc_timestamp(value).isoformat().replace("+00:00", "Z")


def _day(value):
    if not isinstance(value, str):
        raise ValueError("sales_day must be YYYY-MM-DD")
    try:
        result = date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise ValueError("sales_day must be YYYY-MM-DD") from exc
    if result != value:
        raise ValueError("sales_day must be YYYY-MM-DD")
    return result


def _text(value, field):
    if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
        raise ValueError(f"{field} must be a nonempty string")
    return value.strip()


def _sha(value):
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise ValueError("sha256 must contain 64 lowercase hex characters")
    return value


def reject_sensitive_path(path):
    """Reject named credential locations before any open (including symlink targets)."""
    for part in Path(path).parts:
        token = part.casefold()
        if (token in (".ssh", ".aws", ".gnupg", "keychains", ".azure", "gcloud", ".kube")
                or token.startswith((".env", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"))
                or any(s in token for s in ("credential", "secret", "private_key", "private-key",
                                           "api_key", "api-key", "access_token", "refresh_token",
                                           "seed_phrase", "mnemonic"))
                or token in ("wallet.json", "wallet.dat", "auth.json", "token.json", "key.json")
                or token.endswith((".pem", ".key", ".p12", ".pfx", ".keystore"))):
            raise ValueError("credential paths are forbidden")


def _allowed_file(path, allowed_paths):
    path = Path(path)
    if not path.is_absolute():
        raise ValueError("artifact paths must be explicit absolute paths")
    reject_sensitive_path(path)
    resolved = path.resolve(strict=True)
    reject_sensitive_path(resolved)
    if not allowed_paths:
        raise ValueError("an explicit read allowlist is required")
    permitted = False
    for candidate in allowed_paths:
        candidate = Path(candidate)
        if not candidate.is_absolute():
            raise ValueError("allowlist paths must be absolute")
        reject_sensitive_path(candidate)
        candidate = candidate.resolve(strict=True)
        reject_sensitive_path(candidate)
        if resolved == candidate or (candidate.is_dir() and resolved.is_relative_to(candidate)):
            permitted = True
    if not permitted:
        raise ValueError("artifact is outside the caller's allowlist")
    return resolved


def _read_bytes(path, allowed_paths, max_bytes=64 * 1024 * 1024):
    resolved = _allowed_file(path, allowed_paths)
    fd = os.open(resolved, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise ValueError("only single-link regular evidence files are supported")
        if metadata.st_size > max_bytes:
            raise ValueError("artifact exceeds read size limit")
        data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("artifact exceeds read size limit")
        return data


def hash_artifact(path, *, role, allowed_paths, ticket_ids=(), known_at=None, first_seen_at=None):
    """Hash an explicitly allowed poster/response; never inspect neighbouring files."""
    role = _text(role, "artifact role")
    payload = _read_bytes(path, allowed_paths)
    return {"role": role, "path": str(Path(path).resolve()), "sha256": hashlib.sha256(payload).hexdigest(),
            "size_bytes": len(payload), "ticket_ids": sorted({_text(x, "ticket_id") for x in ticket_ids}),
            "known_at": utc_iso(known_at) if known_at is not None else None,
            "first_seen_at": utc_iso(first_seen_at) if first_seen_at is not None else None}


def match_identity(official_match_id, sales_day, *, provider="sporttery", real_match_id=None):
    """A fixture survives sales-day changes; an offered fixture is day-specific.

    Provider IDs must actually be stable. Cross-provider IDs are not automatically
    equated: real_match_id is an explicit, caller-verified alias, never a team guess.
    """
    if type(official_match_id) is int:
        official_match_id = str(official_match_id)
    mid = _text(official_match_id, "official_match_id")
    if _DISPLAY_ID.fullmatch(mid):
        raise ValueError("display match number is not an official permanent ID")
    provider, sales_day = _text(provider, "provider"), _day(sales_day)
    if real_match_id is not None:
        real_match_id = _text(real_match_id, "real_match_id")
        if _DISPLAY_ID.fullmatch(real_match_id):
            raise ValueError("display number is not a real fixture alias")
    fixture_id = canonical_hash(["fixture/v1", real_match_id or [provider, mid]])
    return {"provider": provider, "official_match_id": mid, "sales_day": sales_day,
            "real_match_id": real_match_id, "fixture_id": fixture_id,
            "offer_id": canonical_hash(["fixture-offer/v1", provider, mid, sales_day])}


def _match_rows(matches, sales_day):
    rows = list(matches.values()) if isinstance(matches, dict) else list(matches)
    result, aliases, offers = [], {}, set()
    for row in rows:
        identity = match_identity(row.get("official_match_id"), row.get("sales_day", sales_day),
                                  provider=row.get("provider", "sporttery"),
                                  real_match_id=row.get("real_match_id"))
        if identity["sales_day"] != sales_day or identity["offer_id"] in offers:
            raise ValueError("duplicate or mismatched sales-day fixture")
        offers.add(identity["offer_id"])
        item = {**identity, "match_id": row.get("match_id"), "home": row.get("home"),
                "away": row.get("away"), "kickoff": utc_iso(row["kickoff"]) if row.get("kickoff") else None}
        result.append(item)
        for alias in (item["match_id"], item["official_match_id"], item["fixture_id"], item["offer_id"]):
            if alias is not None:
                alias = str(alias)
                if alias in aliases and aliases[alias]["offer_id"] != identity["offer_id"]:
                    raise ValueError("ambiguous match alias")
                aliases[alias] = item
    return sorted(result, key=lambda x: x["offer_id"]), aliases


def ticket_identity(ticket, *, sales_day, matches):
    """Payoff-content ID, excluding poster title/order, stake, odds and upload ID.

    This is a *plan* identity, not a purchase or decision identity. For two actual
    tickets of this plan the ledger requires two distinct physical ticket IDs.
    """
    sales_day = _day(sales_day)
    _, aliases = _match_rows(matches, sales_day)

    def selection_key(selection, mid, home=None, away=None):
        match = aliases.get(str(mid))
        if match is None:
            raise ValueError("selection lacks a confirmed official match mapping")
        if (home is not None and match["home"] != home) or (away is not None and match["away"] != away):
            raise ValueError("home/away identity mismatch")
        play = _text(selection.get("play"), "play")
        outcome = _text(selection.get("outcome", selection.get("selection")), "outcome")
        line = selection.get("handicap") if play == "RQSPF" else 0
        if (isinstance(line, bool) or not isinstance(line, (int, float))
                or not math.isfinite(line) or int(line) != line):
            raise ValueError("integer handicap must be confirmed explicitly")
        return [match["offer_id"], play, int(line), outcome]

    if "legs" in ticket:
        legs, seen = [], set()
        for leg in ticket["legs"]:
            selections = [selection_key(s, leg.get("match_id"), leg.get("home"), leg.get("away"))
                          for s in leg.get("selections", [])]
            if not selections or len({canonical_hash(s) for s in selections}) != len(selections):
                raise ValueError("empty or duplicate selections")
            mid = selections[0][0]
            if mid in seen:
                raise ValueError("same match repeated in a ticket")
            seen.add(mid)
            legs.append(sorted(selections))
        if not legs:
            raise ValueError("ticket must include legs")
        pass_type = _text(ticket.get("pass_type"), "pass_type")
        if pass_type in ("Single", "单关"):
            pass_type = "Single"
        else:
            pass_type = pass_type.replace("串", "x").replace("X", "x")
        content = ["legs", pass_type, sorted(legs)]
    else:
        selections = [selection_key(s, s.get("match_id")) for s in ticket.get("selections", [])]
        components = []
        for component in ticket.get("components", []):
            indices = component.get("selections", [])
            if not indices or any(type(i) is not int or not 0 <= i < len(selections) for i in indices):
                raise ValueError("invalid component indices")
            keys = [selections[i] for i in indices]
            if len({key[0] for key in keys}) != len(keys):
                raise ValueError("component repeats a real match")
            components.append(sorted(keys))
        if not components or len({canonical_hash(c) for c in components}) != len(components):
            raise ValueError("empty or duplicate components")
        content = ["components", sorted(components)]
    return canonical_hash(["sporttery-plan-content/v1", sales_day, content])


def validate_lineage(observations, *, decision_at):
    """Validate DAG and chronology. Missing metadata downgrades, contradictions raise."""
    decision = utc_timestamp(decision_at)
    nodes, issues = {}, []
    for value in observations:
        node = copy.deepcopy(value)
        oid = _text(node.get("id"), "observation id")
        if oid in nodes:
            raise ValueError("duplicate observation ID")
        parents = node.get("parents", [])
        if not isinstance(parents, list) or any(not isinstance(p, str) or not p for p in parents):
            raise ValueError("parents must be observation IDs")
        if len(set(parents)) != len(parents):
            raise ValueError("duplicate lineage edge")
        node["parents"] = sorted(parents)
        for field in TIME_FIELDS:
            value = node.get(field)
            node[field] = utc_iso(value) if value is not None else None
            if value is None:
                issues.append(f"{oid}:missing_{field}")
            elif utc_timestamp(value) > decision:
                raise ValueError(f"{oid}:{field} is after decision")
        for field in ("observed_at", "checked_at", "quote_updated_at"):
            if node.get(field) is not None:
                node[field] = utc_iso(node[field])
                if utc_timestamp(node[field]) > decision:
                    raise ValueError(f"{oid}:{field} is after decision")
        for field in ("provider", "market_id", "upstream_id"):
            if not node.get(field):
                issues.append(f"{oid}:missing_{field}")
            else:
                _text(node[field], field)
        if node.get("upstream_unverified"):
            issues.append(f"{oid}:upstream_identity_unverified")
        if node.get("content_sha256"):
            _sha(node["content_sha256"])
        else:
            issues.append(f"{oid}:missing_content_sha256")
        for older, newer in (("published_at", "first_seen_at"), ("data_at", "fetched_at"),
                             ("first_seen_at", "fetched_at"), ("first_seen_at", "known_at")):
            if node[older] and node[newer] and utc_timestamp(node[older]) > utc_timestamp(node[newer]):
                raise ValueError(f"{oid}:{older} is after {newer}")
        nodes[oid] = node

    visiting, roots = set(), {}

    def visit(oid):
        if oid not in nodes:
            raise ValueError("dangling lineage parent")
        if oid in visiting:
            raise ValueError("lineage cycle")
        if oid in roots:
            return roots[oid]
        visiting.add(oid)
        node = nodes[oid]
        values = set()
        for parent in node["parents"]:
            values.update(visit(parent))
            parent_known = nodes[parent]["known_at"]
            if parent_known and node["known_at"] and utc_timestamp(parent_known) > utc_timestamp(node["known_at"]):
                raise ValueError("derived evidence predates its parent's availability")
        roots[oid] = values or {oid}
        visiting.remove(oid)
        return roots[oid]

    for oid in sorted(nodes):
        visit(oid)
    # Equal upstream labels OR byte-identical roots join the same provenance group.
    groups = []
    for oid in sorted({r for values in roots.values() for r in values}):
        node = nodes[oid]
        tokens = {f"upstream:{node['upstream_id']}"} if node.get("upstream_id") else {f"unknown:{oid}"}
        if node.get("content_sha256"):
            tokens.add(f"content:{node['content_sha256']}")
        merged = {oid}
        kept = []
        for group in groups:
            if tokens & group["tokens"]:
                tokens.update(group["tokens"])
                merged.update(group["roots"])
            else:
                kept.append(group)
        groups = kept + [{"tokens": tokens, "roots": merged}]
    group_rows = sorted([{"root_ids": sorted(g["roots"]),
                          "upstream_ids": sorted({nodes[r]["upstream_id"] for r in g["roots"]
                                                  if nodes[r].get("upstream_id")})} for g in groups],
                        key=lambda g: g["root_ids"])
    if not nodes:
        issues.append("missing_observations")
    return {"nodes": [nodes[k] for k in sorted(nodes)],
            "roots_by_observation": {k: sorted(v) for k, v in sorted(roots.items())},
            "provenance_groups": group_rows, "provenance_group_count": len(group_rows),
            "independence_established": False,
            "quality": "limited_reconstruction" if issues else "strict_pit",
            "issues": sorted(set(issues))}


def observations_from_references(evidence):
    """Adapt current matches[].references without inventing acquisition evidence.

    Existing lineage is a *declared* upstream group, not proven independence.
    A reference's BTTS/lambda remain in the same node rather than extra votes.
    Hashing its JSON transcription is not a raw-response hash. Parent IDs must
    be explicit observation IDs; absent parent nodes are rejected by validation.
    """
    nodes = []
    for match in evidence.get("matches", []):
        for ref in match.get("references", []):
            rid = ref.get("id", ref.get("reference_id"))
            if rid is None:
                rid = "ref:" + canonical_hash([match.get("match_id"), ref])
            node = {"id": str(rid), "match_id": match.get("match_id"),
                    "provider": ref.get("provider", ref.get("source")),
                    "source_url": ref.get("source_url"), "kind": ref.get("kind"),
                    "upstream_id": ref.get("upstream_id", ref.get("lineage")),
                    "declared_lineage": ref.get("lineage"),
                    "upstream_unverified": ref.get("upstream_verified") is not True,
                    "market_id": ref.get("market_id"),
                    "parents": copy.deepcopy(ref.get("parents", [])),
                    "content_sha256": ref.get("content_sha256", ref.get("raw_response_sha256")),
                    "transcription_sha256": canonical_hash(ref),
                    "observed_at": ref.get("observed_at"),
                    "quote_updated_at": ref.get("quote_updated_at"),
                    **{field: ref.get(field) for field in TIME_FIELDS}}
            nodes.append(node)
        context = match.get("context")
        if context:
            nodes.append({"id": "context:" + canonical_hash([match.get("match_id"), context]),
                          "match_id": match.get("match_id"), "kind": "context",
                          "provider": context.get("provider"), "market_id": context.get("market_id"),
                          "upstream_id": context.get("upstream_id"),
                          "upstream_unverified": context.get("upstream_verified") is not True,
                          "parents": copy.deepcopy(context.get("parents", [])),
                          "content_sha256": context.get("content_sha256"),
                          "transcription_sha256": canonical_hash(context),
                          "checked_at": context.get("checked_at"),
                          "sources": copy.deepcopy(context.get("sources", [])),
                          **{field: context.get(field) for field in TIME_FIELDS}})
    return nodes


def _selected_fixtures(tickets, matches, sales_day):
    fixtures, aliases = _match_rows(matches, sales_day)
    used = set()
    for ticket in tickets:
        for row in ticket.get("legs", ticket.get("selections", [])):
            item = aliases.get(str(row.get("match_id")))
            if item is None:
                raise ValueError("ticket lacks an official fixture mapping")
            used.add(item["offer_id"])
    return [m for m in fixtures if m["offer_id"] in used]


def _manifest_issues(fixtures, lineage, tickets, artifacts, versions, input_hashes, decision_at):
    issues = list(lineage["issues"])
    decision = utc_timestamp(decision_at)
    for fixture in fixtures:
        if not fixture.get("kickoff"):
            issues.append(f"{fixture['offer_id']}:missing_kickoff")
        elif decision >= utc_timestamp(fixture["kickoff"]):
            raise ValueError("decision must precede every leg kickoff")
    ids = {row["ticket_id"] for row in tickets}
    if len(ids) != len(tickets):
        raise ValueError("duplicate ticket upload ID")
    if not tickets or not fixtures:
        issues.append("missing_tickets_or_fixtures")
    raw_hashes, linked = set(), set()
    for row in artifacts:
        _text(row.get("role"), "artifact role")
        _sha(row.get("sha256"))
        if type(row.get("size_bytes")) is not int or row["size_bytes"] < 0:
            raise ValueError("artifact size_bytes must be a nonnegative integer")
        if row.get("path"):
            reject_sensitive_path(row["path"])
        tids = row.get("ticket_ids", [])
        if not isinstance(tids, list) or any(not isinstance(tid, str) for tid in tids) or set(tids) - ids:
            raise ValueError("invalid poster ticket references")
        if row["role"] == "raw_response":
            raw_hashes.add(row["sha256"])
        if row["role"] == "poster":
            linked.update(tids)
            for field in ("first_seen_at", "known_at"):
                if row.get(field) is None:
                    issues.append(f"{row['sha256']}:missing_poster_{field}")
        for field in TIME_FIELDS:
            if row.get(field) is not None and utc_timestamp(row[field]) > decision:
                raise ValueError("artifact chronology is after decision")
        if (row.get("first_seen_at") and row.get("known_at")
                and utc_timestamp(row["first_seen_at"]) > utc_timestamp(row["known_at"])):
            raise ValueError("poster knowledge predates first acquisition")
    issues.extend(f"{tid}:missing_poster_hash" for tid in sorted(ids - linked))
    for node in lineage["nodes"]:
        if node.get("content_sha256") not in raw_hashes:
            issues.append(f"{node['id']}:missing_raw_response_artifact")
    issues.extend(f"missing_{key}_version" for key in REQUIRED_VERSIONS if not versions.get(key))
    issues.extend(f"missing_{key}_input" for key in REQUIRED_INPUTS if key not in input_hashes)
    return sorted(set(issues))


def snapshot_times(snapshot):
    """Adapt explicit receipt fields without fabricating times for old snapshots."""
    receipt = snapshot.get("acquisition_receipt") or {}
    if not isinstance(receipt, dict):
        raise ValueError("official snapshot acquisition receipt must be an object")
    times = {}
    for field in TIME_FIELDS:
        top, captured = snapshot.get(field), receipt.get(field)
        if top is not None and captured is not None and utc_timestamp(top) != utc_timestamp(captured):
            raise ValueError(f"official snapshot acquisition times conflict: {field}")
        times[field] = top if top is not None else captured
    return times


def _validate_input_times(inputs, decision_at):
    decision = utc_timestamp(decision_at)
    for name in ("snapshot", "review", "mentor"):
        doc = inputs.get(name)
        if not isinstance(doc, dict):
            continue
        for field in (*TIME_FIELDS, "generated_at", "observed_at"):
            if doc.get(field) is not None and utc_timestamp(doc[field]) > decision:
                raise ValueError(f"{name}.{field} is after decision")
        if name == "snapshot":
            for field, value in snapshot_times(doc).items():
                if value is not None and utc_timestamp(value) > decision:
                    raise ValueError(f"snapshot acquisition {field} is after decision")
    doc = inputs.get("evidence")
    if isinstance(doc, dict) and doc.get("matches"):
        validate_lineage(observations_from_references(doc), decision_at=decision_at)


def _input_assessment(inputs, lineage, decision_at):
    """Assess actual input contents, not merely whether four empty keys exist."""
    _validate_input_times(inputs, decision_at)
    issues = []
    snapshot = inputs.get("snapshot")
    if not isinstance(snapshot, dict) or not snapshot:
        issues.append("snapshot_acquisition_evidence_missing")
    else:
        times = snapshot_times(snapshot)
        for field in ("fetched_at", "first_seen_at", "known_at"):
            if times.get(field) is None:
                issues.append(f"snapshot:missing_{field}")
        for before, after in (("first_seen_at", "known_at"), ("first_seen_at", "fetched_at")):
            if times.get(before) and times.get(after) and utc_timestamp(times[before]) > utc_timestamp(times[after]):
                raise ValueError("official snapshot acquisition chronology is inconsistent")
    source_nodes = observations_from_references(inputs.get("evidence") or {})
    if not source_nodes:
        issues.append("input_probability_evidence_missing")
    else:
        assessment = validate_lineage(source_nodes, decision_at=decision_at)
        issues.extend(f"input:{issue}" for issue in assessment["issues"])
        declared = {node["id"]: node for node in lineage["nodes"]}
        for source in assessment["nodes"]:
            node = declared.get(source["id"])
            if node is None:
                issues.append(f"{source['id']}:input_source_not_in_dag")
            elif any(source.get(key) != node.get(key) for key in (*TIME_FIELDS, "content_sha256", "upstream_id")):
                raise ValueError("DAG acquisition facts disagree with the frozen reference")
    return sorted(set(issues))


def build_manifest(*, decision_at, sales_day, tickets, matches, observations, artifacts=(),
                   versions=None, inputs=None, environment=None):
    sales_day, decision_at = _day(sales_day), utc_iso(decision_at)
    fixtures = _selected_fixtures(tickets, matches, sales_day)
    lineage = validate_lineage(observations, decision_at=decision_at)
    identities, ids = [], set()
    for item in tickets:
        tid = _text(item.get("id", item.get("ticket_id")), "ticket_id")
        if tid in ids:
            raise ValueError("duplicate ticket upload ID")
        ids.add(tid)
        identities.append({"ticket_id": tid,
                           "plan_id": ticket_identity(item, sales_day=sales_day, matches=fixtures)})
    material = []
    for item in artifacts:
        row = copy.deepcopy(item)
        _text(row.get("role"), "artifact role")
        _sha(row.get("sha256"))
        if type(row.get("size_bytes")) is not int or row["size_bytes"] < 0:
            raise ValueError("artifact size_bytes must be a nonnegative integer")
        if row.get("path"):
            reject_sensitive_path(row["path"])
        row["ticket_ids"] = sorted(set(row.get("ticket_ids", [])))
        if set(row["ticket_ids"]) - ids:
            raise ValueError("poster links to an unknown ticket")
        material.append(row)
    versions = copy.deepcopy(versions or {})
    input_hashes = {k: canonical_hash(v) for k, v in sorted((inputs or {}).items())}
    input_issues = _input_assessment(inputs or {}, lineage, decision_at)
    if inputs and "plan" in inputs:
        if inputs["plan"].get("business_date") != sales_day or inputs["plan"].get("tickets") != tickets:
            raise ValueError("plan input differs from manifest tickets or sales_day")
    issues = _manifest_issues(fixtures, lineage, identities, material, versions, input_hashes, decision_at)
    issues = sorted(set(issues + input_issues))
    result = {"schema_version": MANIFEST_SCHEMA, "sales_day": sales_day,
              "decision_at": decision_at, "time_storage": "UTC", "display_timezone": "Asia/Shanghai",
              "matches": fixtures, "tickets": sorted(identities, key=lambda x: x["ticket_id"]),
              "lineage": lineage, "artifacts": sorted(material, key=canonical_hash),
              "versions": versions, "input_sha256": input_hashes,
              "input_quality_issues": input_issues,
              "environment": copy.deepcopy(environment) if environment is not None else {
                  "python": platform.python_version(), "implementation": platform.python_implementation(),
                  "system": platform.system(), "machine": platform.machine(), "random_seed": None},
              "quality": "limited_reconstruction" if issues else "strict_pit",
              "issues": issues,
              "attestation": "caller_recorded_times_and_hashes_not_external_timestamp_proof"}
    result["manifest_sha256"] = canonical_hash(result)
    return result


def verify_manifest(manifest, *, inputs=None, allowed_paths=None):
    """Revalidate content/chronology; disk rehash is opt-in and allowlist-constrained."""
    value = copy.deepcopy(manifest)
    claimed = value.pop("manifest_sha256", None)
    if value.get("schema_version") != MANIFEST_SCHEMA or _sha(claimed) != canonical_hash(value):
        raise ValueError("manifest integrity mismatch")
    decision = utc_timestamp(value["decision_at"])
    fixtures, _ = _match_rows(value["matches"], value["sales_day"])
    for match in fixtures:
        if match["kickoff"] and decision >= utc_timestamp(match["kickoff"]):
            raise ValueError("decision must precede every leg kickoff")
    lineage = validate_lineage(value["lineage"]["nodes"], decision_at=value["decision_at"])
    if lineage != value["lineage"]:
        raise ValueError("lineage summary mismatch")
    if inputs is not None:
        if _input_assessment(inputs, lineage, value["decision_at"]) != value["input_quality_issues"]:
            raise ValueError("input evidence assessment differs from frozen manifest")
        for name, digest in value["input_sha256"].items():
            if name not in inputs or canonical_hash(inputs[name]) != digest:
                raise ValueError(f"frozen input mismatch: {name}")
        if "plan" in inputs:
            identities = sorted([{"ticket_id": t.get("id", t.get("ticket_id")),
                                  "plan_id": ticket_identity(t, sales_day=value["sales_day"], matches=fixtures)}
                                 for t in inputs["plan"].get("tickets", [])], key=lambda x: x["ticket_id"])
            if identities != value["tickets"] or inputs["plan"].get("business_date") != value["sales_day"]:
                raise ValueError("manifest ticket identity mismatch")
    verified = []
    if allowed_paths is not None:
        for row in value["artifacts"]:
            if not row.get("path"):
                raise ValueError("artifact has no caller-verifiable local path")
            # A frozen bundle may have been relocated after it was written (for example
            # from ~/Documents to ~/Desktop).  The manifest keeps the original absolute
            # paths.  Try the recorded path first, then the same relative path under a
            # caller-allowed root, then the recorded path itself when it still exists.
            # Every candidate is still content-checked against the frozen hash.
            candidates = [Path(row["path"])]
            for allowed in allowed_paths:
                root = Path(allowed)
                if not root.is_absolute():
                    continue
                parts = Path(row["path"]).parts
                if root.name in parts:
                    index = len(parts) - 1 - list(reversed(parts)).index(root.name)
                    candidates.append(root.joinpath(*parts[index + 1:]))
                candidates.append(root / Path(row["path"]).name)
                candidates.append(root / "code" / Path(row["path"]).name)
            actual, mismatch = None, None
            seen = set()
            for candidate in candidates:
                key = str(candidate)
                if key in seen:
                    continue
                seen.add(key)
                try:
                    checked = hash_artifact(str(candidate), role=row["role"], allowed_paths=[str(candidate)])
                except (ValueError, OSError):
                    continue
                if (checked["sha256"], checked["size_bytes"]) == (row["sha256"], row["size_bytes"]):
                    actual = checked
                    break
                mismatch = checked
            if actual is None:
                if mismatch is not None:
                    raise ValueError("artifact content mismatch")
                raise ValueError("artifact is outside the caller's allowlist")
            verified.append(row["sha256"])
    issues = _manifest_issues(fixtures, lineage, value["tickets"], value["artifacts"],
                              value["versions"], value["input_sha256"], value["decision_at"])
    issues = sorted(set(issues + value["input_quality_issues"]))
    quality = "limited_reconstruction" if issues else "strict_pit"
    if value["issues"] != issues or value["quality"] != quality:
        raise ValueError("manifest evidence quality claim does not match its contents")
    return {"valid": True, "quality": value["quality"], "issues": value["issues"],
            "inputs_verified": inputs is not None, "artifacts_verified": verified,
            "external_time_attestation": False}


def inventory_entry(plan, *, review=None, mentor=None, evidence=None, annotations=None,
                    snapshot=None, manifest=None, history=_MISSING, allowed_paths=None):
    """Read-only adapter: keep EVERY submitted ticket, including pending/unavailable.

    Legacy observed_at is preserved, never renamed first_seen_at. Unmapped legacy
    rows use an explicitly provisional local key, not a permanent fixture ID.
    """
    day = _day(plan["business_date"])
    for doc in (review, mentor, evidence, annotations, snapshot):
        if doc and doc.get("business_date", day) != day:
            raise ValueError("frozen document sales-day mismatch")
    issues, checked = [], None
    verified_legacy = []
    # v1 used JSON's default separators; do not compare its hashes to v2 canonical bytes.
    def legacy_hash(value):
        return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                         allow_nan=False).encode("utf-8")).hexdigest()
    for holder, field, name, doc in (
        (review, "plan_sha256", "plan", plan), (review, "snapshot_sha256", "snapshot", snapshot),
        (review, "evidence_sha256", "evidence", evidence), (mentor, "review_sha256", "review", review),
        (mentor, "annotations_sha256", "annotations", annotations),
    ):
        expected = (holder or {}).get(field)
        if expected is not None and doc is not None:
            if legacy_hash(doc) != expected:
                raise ValueError(f"legacy frozen input hash mismatch: {name}")
            verified_legacy.append(name)
        elif expected is not None:
            issues.append(f"legacy_hashed_input_not_provided:{name}")
    if manifest is not None:
        bundle = {"plan": plan, "review": review, "mentor": mentor,
                  "evidence": evidence, "annotations": annotations, "snapshot": snapshot}
        if history is not _MISSING:
            bundle["history"] = history
        checked = verify_manifest(manifest, inputs=bundle, allowed_paths=allowed_paths)
    quality = checked["quality"] if checked else ("limited_reconstruction" if review or evidence or snapshot else "poster_only")
    if not checked:
        issues.append("no_verified_point_in_time_manifest")
    elif any(doc is not None and name not in manifest["input_sha256"] for name, doc in (("review", review), ("mentor", mentor))):
        quality = "limited_reconstruction"
        issues.append("prediction_or_recommendation_not_bound_in_manifest")
    matches = (review or {}).get("matches", [])
    decision = (review or {}).get("generated_at", (manifest or {}).get("decision_at"))
    if decision is not None:
        decision = utc_iso(decision)
        try:
            selected_matches = _selected_fixtures(plan.get("tickets", []), matches, day)
        except ValueError:
            selected_matches = []
            issues.append("legacy_match_identity_missing_or_ambiguous")
        for item in selected_matches:
            if item.get("kickoff") and utc_timestamp(decision) >= utc_timestamp(item["kickoff"]):
                issues.append("historical_decision_not_before_all_kickoffs")
        if checked and decision != manifest["decision_at"]:
            raise ValueError("review decision time differs from manifest")
        if evidence:
            try:
                validate_lineage(observations_from_references(evidence), decision_at=decision)
            except ValueError as exc:
                if checked:
                    raise
                issues.append(f"legacy_time_or_lineage_invalid:{exc}")
    rows, ids = [], set()
    reviewed = {r.get("id", r.get("ticket_id")): r for r in (review or {}).get("tickets", [])}
    mentored = {r.get("ticket_id", r.get("id")): r for r in (mentor or {}).get("rows", (mentor or {}).get("tickets", []))}
    notes = {r.get("ticket_id", r.get("id")): r for r in (annotations or {}).get("tickets", [])}
    for ticket in plan.get("tickets", []):
        tid = _text(ticket.get("id", ticket.get("ticket_id")), "ticket_id")
        if tid in ids:
            raise ValueError("duplicate ticket upload ID")
        ids.add(tid)
        row_issues = []
        try:
            row_matches = _selected_fixtures([ticket], matches or (manifest or {}).get("matches", []), day)
            pid = ticket_identity(ticket, sales_day=day, matches=row_matches)
            provisional = False
        except ValueError as exc:
            if checked and quality == "strict_pit":
                raise
            pid = canonical_hash(["legacy-provisional-plan", day, ticket])
            provisional = True
            row_matches = []
            row_issues.append(str(exc))
        current = {**reviewed.get(tid, {}), **mentored.get(tid, {})}
        note = {**notes.get(tid, {}), **current}
        status = current.get("status") or ("unavailable" if current.get("unavailable") else current.get("action")) or "pending"
        rows.append({"ticket_id": tid, "plan_id": pid, "provisional_identity": provisional,
                     "status": status, "quality": quality, "issues": row_issues,
                     "ticket_sha256": canonical_hash(ticket), "decision_at": decision,
                     "series_id": note.get("series_id"), "series_title": note.get("series_title"),
                     "label": note.get("label"), "semantics_confirmed": note.get("semantics_confirmed"),
                     "fixture_ids": sorted({m["fixture_id"] for m in row_matches}),
                     "was_recommended": current.get("buy_qualified") is True})
    return {"schema_version": INVENTORY_SCHEMA, "sales_day": day, "quality": quality,
            "decision_at": decision, "tickets": rows, "issues": issues,
            "legacy_hashes_verified": sorted(set(verified_legacy)),
            "plan_sha256": canonical_hash(plan), "prediction_or_profit_validated": False}


def read_inventory(run_dir, *, allowed_paths):
    """Read known frozen JSON names only; no directory enumeration or default path."""
    root = Path(run_dir)
    if not root.is_absolute():
        raise ValueError("run_dir must be an explicit absolute path")

    def load(name):
        path = root / name
        if not path.exists():
            return None
        def pairs(values):
            obj = {}
            for key, val in values:
                if key in obj:
                    raise ValueError("duplicate JSON key")
                obj[key] = val
            return obj
        def nonfinite(_):
            raise ValueError("non-finite JSON")
        return json.loads(_read_bytes(path, allowed_paths), object_pairs_hook=pairs, parse_constant=nonfinite)

    plan = load("shop_plan.json")
    if plan is None:
        raise ValueError("frozen shop_plan.json is required")
    manifest, old_manifest = load("manifest.json"), load("evidence_manifest.json")
    if manifest is not None and old_manifest is not None and manifest != old_manifest:
        raise ValueError("conflicting frozen manifest sidecars")
    manifest = manifest if manifest is not None else old_manifest
    history = load("history.json") if (root / "history.json").exists() else _MISSING
    if history is _MISSING and (manifest or {}).get("input_sha256", {}).get("history") == canonical_hash(None):
        history = None
    return inventory_entry(plan, review=load("review.json"), mentor=load("mentor.json"),
                           evidence=load("evidence.json"), annotations=load("annotations.json"),
                           snapshot=load("snapshot.json"), manifest=manifest, history=history,
                           allowed_paths=allowed_paths)
