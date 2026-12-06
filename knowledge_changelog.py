"""Deterministic software and committed-knowledge timelines from trusted Git objects."""
import hashlib
import heapq
import json
import os
from datetime import date, datetime, timezone
from itertools import count
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit


REPOSITORY_URL = "https://github.com/yohi/agent-compass"
REGISTRY_FILES = (
    "registry/practices.json",
    "registry/sources.json",
    "registry/targets.json",
    "registry/generation.json",
    "registry/model-selection.json",
)
MAX_COMMITS = 5000
MAX_ENTRIES = 10000
MAX_BLOB_BYTES = 16 * 1024 * 1024
MAX_SERIALIZED_BYTES = 4 * 1024 * 1024
MAX_TEXT = 1200
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
COMMIT_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
VERSION_HEADING = re.compile(r"^##\s+(\S+)\s+—\s+(.+?)\s*$")
VERIFIED_PR_MERGES = {
    "fd9c0a407d83ac2021007ca839f088dfac799b67": 4,
    "2a34a53ca1a073d4bac07a1466474382ef5ed8c4": 17,
}

INSPECTION_FIELDS = {
    "checked", "inspected", "reviewed", "expires", "last_attempt_at", "last_error",
}
WITHDRAWN_STATES = {"WITHDRAWN"}
RETIRED_STATES = {"DEPRECATED", "RETIRED", "SUPERSEDED"}
SELECTION_PUBLIC_FIELDS = {
    "selection_task": {"id", "ja", "en"},
    "selection_model": {"id", "family", "name"},
    "selection_source": {
        "id", "publisher", "url", "model_ids", "kind", "inspected", "expires",
        "verification_state",
    },
    "selection_evidence": {
        "id", "source", "model", "tasks", "kind", "locator", "ja", "en",
        "effort", "limitations", "reviewed", "state", "state_reason",
    },
    "selection_benchmark": {
        "id", "publisher", "url", "kind", "version", "inspected", "license",
        "limitations",
    },
    "selection_evaluation": set(),
}

RECORD_LABELS = {
    "practice": ("practice", "プラクティス"),
    "source": ("source", "情報源"),
    "target": ("target", "対象"),
    "generation_harness": ("generation harness", "生成ハーネス"),
    "generation_framework": ("generation framework", "生成フレームワーク"),
    "generation_placement": ("generation placement", "生成配置"),
    "selection_task": ("selection task", "選択タスク"),
    "selection_model": ("selection model", "選択モデル"),
    "selection_source": ("selection source", "選択情報源"),
    "selection_evidence": ("selection evidence", "選択根拠"),
    "selection_benchmark": ("selection benchmark", "選択ベンチマーク"),
    "selection_evaluation": ("selection evaluation", "選択評価"),
    "selection_policy": ("selection policy", "選択ポリシー"),
}
CHANGE_LABELS = {
    "added": ("added", "追加"),
    "updated": ("updated", "更新"),
    "retired": ("retired", "終了"),
    "withdrawn": ("withdrawn", "撤回"),
    "inspection_metadata": ("inspection metadata updated", "確認メタデータ更新"),
}


def _git(repo, *args, check=True, text=True):
    env = dict(os.environ)
    env["GIT_NO_LAZY_FETCH"] = "1"
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=False,
        capture_output=True,
        text=text,
        env=env,
    )
    if check and result.returncode:
        raise ValueError("trusted Git history is unavailable")
    return result


def _canonical(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")


def _object_id(repo, revision):
    if not isinstance(revision, str) or not COMMIT_SHA.fullmatch(revision):
        raise ValueError("history head must be a full commit identity")
    resolved = _git(repo, "rev-parse", "--verify", f"{revision}^{{commit}}").stdout.strip()
    if not COMMIT_SHA.fullmatch(resolved):
        raise ValueError("invalid Git commit identity")
    return resolved


def _tree_blob(repo, commit, path):
    """Return one committed blob, None only when the path is absent."""
    tree = _git(repo, "ls-tree", "-z", commit, "--", path, text=False).stdout
    if not tree:
        return None
    row = tree.split(b"\0", 1)[0]
    metadata, separator, name = row.partition(b"\t")
    if not separator or name.decode("utf-8", "strict") != path:
        raise ValueError("unexpected Git tree path")
    mode, kind, object_id = metadata.decode("ascii").split(" ")
    if kind != "blob" or mode not in {"100644", "100755"}:
        raise ValueError("registry history contains a non-file object")
    size_text = _git(repo, "cat-file", "-s", object_id).stdout.strip()
    try:
        size = int(size_text)
    except ValueError as exc:
        raise ValueError("invalid Git blob size") from exc
    if size < 0 or size > MAX_BLOB_BYTES:
        raise ValueError("committed history blob exceeds the configured bound")
    body = _git(repo, "cat-file", "blob", object_id, text=False).stdout
    if len(body) != size:
        raise ValueError("committed Git blob is incomplete")
    return body


def _json_at(repo, commit, path):
    raw = _tree_blob(repo, commit, path)
    if raw is None:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid committed registry JSON") from exc


def _text_at(repo, commit, path):
    raw = _tree_blob(repo, commit, path)
    if raw is None:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("invalid committed text file") from exc


def _snapshot_at(repo, commit):
    return {path: _json_at(repo, commit, path) for path in REGISTRY_FILES}


def _validated_snapshot(snapshot):
    for path in REGISTRY_FILES:
        _records(path, snapshot.get(path))
    return snapshot


def _changed_registry_files(repo, parent, commit):
    result = _git(
        repo, "diff", "--name-only", "--no-renames", "--no-ext-diff",
        "--no-textconv", parent, commit, "--", *REGISTRY_FILES,
    )
    return {line for line in result.stdout.splitlines() if line in REGISTRY_FILES}


def _indexed(rows):
    if rows is None:
        return {}
    if not isinstance(rows, list):
        raise ValueError("invalid registry record collection")
    result = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise ValueError("registry record has no stable ID")
        if row["id"] in result:
            raise ValueError("duplicate registry record ID")
        result[row["id"]] = row
    return result


def _generation_records(data):
    if not isinstance(data, dict):
        return {}
    result = {}
    harnesses = data.get("harnesses", {})
    if isinstance(harnesses, dict):
        for ident, row in harnesses.items():
            if isinstance(row, dict):
                result["harness:" + ident] = {"id": ident, **row}
    frameworks = data.get("frameworks", [])
    if isinstance(frameworks, list):
        for value in frameworks:
            ident = value if isinstance(value, str) else (
                value.get("id") if isinstance(value, dict) else None
            )
            if isinstance(ident, str):
                record = value if isinstance(value, dict) else {"name": value}
                result["framework:" + ident] = {"id": ident, **record}
    placements = data.get("placements", [])
    if isinstance(placements, list):
        for index, row in enumerate(placements):
            if isinstance(row, dict):
                ident = row.get("id") or row.get("practice_id") or str(index)
                result["placement:" + str(ident)] = {"id": str(ident), **row}
    return result


def _records(path, data):
    if path == "registry/generation.json":
        if data is None:
            return {}, "generation"
        if not isinstance(data, dict):
            raise ValueError("invalid generation registry")
        rows = _generation_records(data)
        if any(not isinstance(value, dict) for value in rows.values()):
            raise ValueError("invalid generation registry")
        return rows, "generation"
    if path == "registry/model-selection.json":
        if data is None:
            return {}, "selection"
        if not isinstance(data, dict):
            raise ValueError("invalid model-selection registry")
        result = {}
        types = (
            ("tasks", "selection_task"),
            ("models", "selection_model"),
            ("sources", "selection_source"),
            ("evidence", "selection_evidence"),
            ("benchmarks", "selection_benchmark"),
            ("evaluations", "selection_evaluation"),
        )
        for key, record_type in types:
            for ident, record in _indexed(data.get(key, [])).items():
                result[record_type + ":" + ident] = record
        if "policy" in data and not isinstance(data["policy"], dict):
            raise ValueError("invalid selection policy")
        if isinstance(data.get("policy"), dict):
            result["selection_policy:policy"] = data["policy"]
        return result, "selection"
    record_type = {
        "registry/practices.json": "practice",
        "registry/sources.json": "source",
        "registry/targets.json": "target",
    }[path]
    if data is None:
        return {}, record_type
    return _indexed(data), record_type


def _plain_fields(record, record_type):
    """Project only bounded, public registry fields into history entries."""
    allowed = {
        "id", "name", "publisher", "target", "kind", "category", "status",
        "en", "ja", "scope", "local_eval", "reviewed", "checked", "inspected",
        "expires", "verification_state", "state", "state_reason", "family",
        "model_ids", "source", "evidence", "practice_id", "placement",
        "native_file", "url",
    }
    if record_type in SELECTION_PUBLIC_FIELDS:
        allowed = SELECTION_PUBLIC_FIELDS[record_type]
    result = {}
    for key in sorted(allowed.intersection(record)):
        value = record[key]
        if isinstance(value, str):
            if key == "url":
                safe = _https_url(value)
                if safe is None:
                    continue
                value = safe
            result[key] = value[:MAX_TEXT]
        elif isinstance(value, (bool, int, float)) or value is None:
            result[key] = value
        elif isinstance(value, list):
            result[key] = [
                item[:MAX_TEXT] if isinstance(item, str) else item
                for item in value[:20]
                if isinstance(item, (str, bool, int, float)) or item is None
            ]
    return result


def _https_url(value):
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            return None
        if parsed.port not in (None, 443):
            return None
    except ValueError:
        return None
    return value


def _source_maps(snapshot):
    registry = _indexed(snapshot.get("registry/sources.json"))
    selection, _ = _records(
        "registry/model-selection.json",
        snapshot.get("registry/model-selection.json"),
    )
    selection_sources = {
        key.split(":", 1)[1]: row
        for key, row in selection.items()
        if key.startswith("selection_source:")
    }
    return registry, selection_sources


def _source_links(record_type, record, snapshot):
    registry_sources, selection_sources = _source_maps(snapshot)
    related = {}
    if record_type in {"source", "selection_source"}:
        related[record.get("id", "")] = record
    elif record_type == "selection_evidence":
        source_id = record.get("source")
        if isinstance(source_id, str) and source_id in selection_sources:
            related[source_id] = selection_sources[source_id]
    else:
        ids = record.get("evidence", [])
        if isinstance(ids, list):
            for source_id in ids:
                if isinstance(source_id, str) and source_id in registry_sources:
                    related[source_id] = registry_sources[source_id]
    result = []
    for ident, source in sorted(related.items()):
        url = _https_url(source.get("url"))
        if url:
            result.append({
                "id": ident,
                "publisher": str(source.get("publisher") or ident)[:MAX_TEXT],
                "url": url,
            })
    return result


def _state(record):
    for field in ("state", "verification_state", "status"):
        value = record.get(field)
        if isinstance(value, str):
            return value.upper()
    return ""


def _change_type(record_type, before, after):
    if before is None:
        return "added"
    if after is None:
        return "retired"
    if _state(after) in WITHDRAWN_STATES:
        return "withdrawn"
    if _state(after) in RETIRED_STATES:
        return "retired"
    if record_type in {"source", "selection_source", "selection_evidence"}:
        old_core = {key: value for key, value in before.items()
                    if key not in INSPECTION_FIELDS}
        new_core = {key: value for key, value in after.items()
                    if key not in INSPECTION_FIELDS}
        if old_core == new_core and before != after:
            return "inspection_metadata"
    return "updated"


def _summary(record_type, change_type, ident):
    en_type, ja_type = RECORD_LABELS.get(
        record_type, (record_type.replace("_", " "), record_type.replace("_", " ")),
    )
    en_change, ja_change = CHANGE_LABELS[change_type]
    if change_type == "inspection_metadata":
        return {
            "en": f"Updated inspection metadata for {en_type} {ident}.",
            "ja": f"{ja_type} {ident} の確認メタデータを更新。",
        }
    return {
        "en": f"{en_change.capitalize()} {en_type} {ident}.",
        "ja": f"{ja_type} {ident} を{ja_change}。",
    }


def _summary_counts(entries):
    grouped = {}
    for entry in entries:
        key = (entry["record_type"], entry["change_type"])
        grouped[key] = grouped.get(key, 0) + 1
    english = []
    japanese = []
    for (record_type, change_type), count in sorted(grouped.items()):
        en_type, ja_type = RECORD_LABELS.get(
            record_type, (record_type.replace("_", " "), record_type.replace("_", " ")),
        )
        if record_type == "selection_evidence":
            en_plural = "selection evidence record" + ("s" if count != 1 else "")
        else:
            en_plural = en_type + ("s" if count != 1 else "")
        action = {
            "added": "added",
            "updated": "updated",
            "retired": "retired",
            "withdrawn": "withdrawn",
            "inspection_metadata": "had inspection metadata updated",
        }[change_type]
        english.append(f"{count} {en_plural} {action}")
        japanese.append(f"{count}件の{ja_type}を{CHANGE_LABELS[change_type][1]}")
    return {
        "en": ", ".join(english) + " in the latest knowledge commit.",
        "ja": "最新のナレッジコミットで" + "、".join(japanese) + "。",
    }


def _entry_id(commit, record_type, ident, change_type):
    return hashlib.sha256(_canonical({
        "commit": commit,
        "record_type": record_type,
        "record_id": ident,
        "change_type": change_type,
    })).hexdigest()


def _entry(repo, commit, parents, timestamp, record_type, ident, change_type,
           before, after, before_snapshot, after_snapshot):
    selected = after if after is not None else before
    chosen_snapshot = after_snapshot if after is not None else before_snapshot
    entry = {
        "id": _entry_id(commit, record_type, ident, change_type),
        "timeline": "knowledge",
        "change_type": change_type,
        "record_type": record_type,
        "record_id": ident,
        "commit": commit,
        "commit_url": f"{REPOSITORY_URL}/commit/{commit}",
        "commit_utc": timestamp,
        "summary": _summary(record_type, change_type, ident),
        "source_links": _source_links(record_type, selected, chosen_snapshot),
        "before": _plain_fields(before, record_type) if before is not None else None,
        "after": _plain_fields(after, record_type) if after is not None else None,
        "pull_request": None,
    }
    if len(parents) > 1:
        number = VERIFIED_PR_MERGES.get(commit)
        if number is not None:
            entry["pull_request"] = {
                "number": number,
                "url": f"{REPOSITORY_URL}/pull/{number}",
            }
    return entry


def _commit_utc(repo, commit):
    value = _git(repo, "show", "-s", "--format=%cI", commit).stdout.strip()
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError
    except ValueError as exc:
        raise ValueError("commit timestamp is unavailable") from exc
    return parsed.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _iter_software_entries(changelog_text):
    """Parse explicit CHANGELOG.md release labels; never date Unreleased."""
    ordinals = {}
    current = None
    for line in changelog_text.splitlines():
        heading = VERSION_HEADING.fullmatch(line.strip())
        if heading:
            version, label = heading.groups()
            try:
                release_date = date.fromisoformat(label).isoformat()
            except ValueError:
                release_date = None
            if not DATE.fullmatch(label):
                release_date = None
            current = {
                "version": version,
                "release_label": label,
                "release_date": release_date,
            }
            continue
        if current is None or not line.startswith("- "):
            continue
        summary = " ".join(line[2:].split())
        if not summary:
            continue
        ordinal = ordinals.get(current["version"], 0)
        ordinals[current["version"]] = ordinal + 1
        identity = hashlib.sha256(_canonical({
            "version": current["version"], "ordinal": ordinal, "summary": summary,
        })).hexdigest()
        yield {
            "id": identity,
            "timeline": "software",
            **current,
            "summary": {"en": summary, "ja": None},
            "summary_language": "en",
        }


def software_entries(changelog_text):
    return list(_iter_software_entries(changelog_text))


def _date_sort(entry):
    if entry["timeline"] == "software":
        if entry.get("release_date"):
            stamp = entry["release_date"] + "T00:00:00Z"
        else:
            stamp = ""
    else:
        stamp = entry.get("commit_utc", "")
    return stamp, entry["id"]


def history(repo_path, head, strict=True):
    """Build a bounded, deterministic first-parent changelog from Git objects."""
    repo = Path(repo_path)
    head = _object_id(repo, head)
    shallow = _git(repo, "rev-parse", "--is-shallow-repository").stdout.strip() == "true"
    if strict and shallow:
        raise ValueError("strict knowledge history requires a complete Git checkout")

    revs = _git(
        repo, "rev-list", "--first-parent", "--parents",
        f"--max-count={MAX_COMMITS + 1}", head,
        check=False,
    )
    if revs.returncode:
        if strict:
            raise ValueError("first-parent history is unavailable")
    rows = []
    for line in revs.stdout.splitlines():
        pieces = line.split()
        if pieces and all(COMMIT_SHA.fullmatch(part) for part in pieces):
            rows.append((pieces[0], pieces[1:]))
    incomplete = shallow or revs.returncode != 0 or len(rows) > MAX_COMMITS
    if len(rows) > MAX_COMMITS:
        if strict:
            raise ValueError("first-parent history exceeds the configured bound")
        rows = rows[:MAX_COMMITS]
    if strict and not rows:
        raise ValueError("first-parent history is empty")

    known_commits = {commit for commit, _ in rows}
    if rows:
        boundary_parent = rows[-1][1][0] if rows[-1][1] else None
        if boundary_parent is not None and boundary_parent not in known_commits:
            incomplete = True
            if strict:
                raise ValueError("first-parent history has a missing parent")

    entries = []
    retained = []
    retained_bytes = 0
    sequence = count()

    def add_entry(entry):
        nonlocal retained_bytes, incomplete
        size = len(json.dumps(
            entry, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8"))
        if strict:
            if len(entries) >= MAX_ENTRIES:
                raise ValueError("knowledge changelog exceeds the configured bound")
            if retained_bytes + size > MAX_SERIALIZED_BYTES:
                raise ValueError("serialized knowledge changelog exceeds the portal byte bound")
            entries.append(entry)
            retained_bytes += size
            return
        heapq.heappush(retained, (_date_sort(entry), next(sequence), size, entry))
        retained_bytes += size
        while len(retained) > MAX_ENTRIES or retained_bytes > MAX_SERIALIZED_BYTES:
            _, _, removed_size, _ = heapq.heappop(retained)
            retained_bytes -= removed_size
            incomplete = True

    latest_knowledge_commit = None
    if rows:
        oldest_commit = rows[-1][0]
        try:
            current = _validated_snapshot(_snapshot_at(repo, oldest_commit))
        except ValueError:
            if strict:
                raise
            current = {}
            incomplete = True
            rows = []
            known_commits = set()
        gap = False
        chronological = list(reversed(rows))
        for commit, parents in chronological:
            if gap:
                try:
                    current = _validated_snapshot(_snapshot_at(repo, commit))
                    gap = False
                except ValueError:
                    continue
                # Use a complete tree as a new baseline; omit the gap commit's delta.
                continue
            if not parents:
                # The true root inventory is a baseline, not an adoption event.
                continue
            parent = parents[0]
            if parent not in known_commits:
                incomplete = True
                continue
            try:
                changed_paths = _changed_registry_files(repo, parent, commit)
                if not changed_paths:
                    continue
                next_snapshot = dict(current)
                for path in changed_paths:
                    next_snapshot[path] = _json_at(repo, commit, path)
                changes = []
                for path in sorted(changed_paths):
                    old_records, record_type = _records(path, current.get(path))
                    new_records, _ = _records(path, next_snapshot.get(path))
                    if record_type == "generation":
                        pairs = {
                            key: kind
                            for key, kind in (
                                ("harness:", "generation_harness"),
                                ("framework:", "generation_framework"),
                                ("placement:", "generation_placement"),
                            )
                        }
                    else:
                        pairs = None
                    ids = sorted(set(old_records) | set(new_records))
                    for key in ids:
                        before = old_records.get(key)
                        after = new_records.get(key)
                        if before == after:
                            continue
                        if pairs is not None:
                            prefix = key.split(":", 1)[0] + ":"
                            actual_type = pairs[prefix]
                            ident = key.split(":", 1)[1]
                        elif record_type == "selection":
                            actual_type, ident = key.split(":", 1)
                        else:
                            actual_type, ident = record_type, key
                        change_type = _change_type(actual_type, before, after)
                        changes.append((actual_type, ident, change_type, before, after))
                timestamp = _commit_utc(repo, commit)
                if changes:
                    latest_knowledge_commit = commit
                for actual_type, ident, change_type, before, after in changes:
                    add_entry(_entry(
                        repo, commit, parents, timestamp, actual_type, ident,
                        change_type, before, after, current, next_snapshot,
                    ))
                current = next_snapshot
            except ValueError:
                if strict:
                    raise
                incomplete = True
                # An unreadable tree breaks the delta chain; later commits cannot
                # be compared safely until a complete snapshot becomes the baseline.
                try:
                    current = _validated_snapshot(_snapshot_at(repo, commit))
                except ValueError:
                    gap = True
                continue

    try:
        changelog_text = _text_at(repo, head, "CHANGELOG.md")
    except ValueError:
        if strict:
            raise
        changelog_text = None
        incomplete = True
    for entry in _iter_software_entries(changelog_text or ""):
        add_entry(entry)
    if not strict:
        entries = [row[3] for row in retained]
    knowledge = [entry for entry in entries if entry["timeline"] == "knowledge"]
    commit_counts = {}
    for entry in knowledge:
        commit = entry["commit"]
        key = (entry["record_type"], entry["change_type"])
        commit_counts.setdefault(commit, {})
        commit_counts[commit][key] = commit_counts[commit].get(key, 0) + 1
    for entry in knowledge:
        entry["commit_change_counts"] = [
            {
                "record_type": record_type,
                "change_type": change_type,
                "count": count,
            }
            for (record_type, change_type), count
            in sorted(commit_counts[entry["commit"]].items())
        ]
    entries.sort(key=_date_sort, reverse=True)
    knowledge = [entry for entry in entries if entry["timeline"] == "knowledge"]
    change_counts = {}
    for entry in knowledge:
        change_counts[entry["change_type"]] = change_counts.get(entry["change_type"], 0) + 1
    result = {
        "schema_version": 1,
        "history_complete": not incomplete,
        "entries": entries,
        "latest_knowledge_update": None,
        "latest_change_summary": None,
        "counts": {
            "knowledge": len(knowledge),
            "software": sum(entry["timeline"] == "software" for entry in entries),
            "by_change_type": dict(sorted(change_counts.items())),
        },
    }

    def update_latest():
        latest_entries = [
            entry for entry in result["entries"]
            if entry["timeline"] == "knowledge"
            and entry["commit"] == latest_knowledge_commit
        ]
        result["latest_knowledge_update"] = (
            latest_entries[0]["commit_utc"] if latest_entries else None
        )
        result["latest_change_summary"] = (
            _summary_counts(latest_entries) if latest_entries else None
        )

    update_latest()

    def encoded_size():
        return len((json.dumps(
            result, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ) + "\n").encode("utf-8"))

    entry_sizes = [
        len(json.dumps(
            entry, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8"))
        for entry in result["entries"]
    ]
    entry_bytes = sum(entry_sizes)

    def projected_size():
        empty = dict(result)
        empty["entries"] = []
        envelope_size = len((json.dumps(
            empty, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ) + "\n").encode("utf-8"))
        array_size = 2 + entry_bytes + max(0, len(entry_sizes) - 1)
        return envelope_size - 2 + array_size

    if projected_size() > MAX_SERIALIZED_BYTES:
        if strict:
            raise ValueError("serialized knowledge changelog exceeds the portal byte bound")
        result["history_complete"] = False
        while result["entries"] and projected_size() > MAX_SERIALIZED_BYTES:
            removed = result["entries"].pop()
            entry_bytes -= entry_sizes.pop()
            if removed["timeline"] == "knowledge":
                knowledge = [entry for entry in result["entries"]
                             if entry["timeline"] == "knowledge"]
                counts = {}
                for entry in knowledge:
                    counts[entry["change_type"]] = counts.get(entry["change_type"], 0) + 1
                result["counts"]["knowledge"] = len(knowledge)
                result["counts"]["by_change_type"] = dict(sorted(counts.items()))
            else:
                result["counts"]["software"] -= 1
            update_latest()
        if projected_size() > MAX_SERIALIZED_BYTES:
            raise ValueError("serialized changelog metadata exceeds the portal byte bound")
        if encoded_size() > MAX_SERIALIZED_BYTES:
            raise ValueError("serialized changelog exceeds the portal byte bound")
    return result


def snapshot_metadata(history_data, registry_sha256, selection_sha256, head):
    """Add stable source identities and latest knowledge facts to a site snapshot."""
    if not isinstance(registry_sha256, str) or not SHA256.fullmatch(registry_sha256):
        raise ValueError("invalid registry digest")
    if not isinstance(selection_sha256, str) or not SHA256.fullmatch(selection_sha256):
        raise ValueError("invalid model-selection digest")
    if head is not None and (
        not isinstance(head, str) or not COMMIT_SHA.fullmatch(head)
    ):
        raise ValueError("invalid source commit")
    if not isinstance(history_data, dict) or history_data.get("schema_version") != 1:
        raise ValueError("invalid knowledge history")
    return {
        "registry_sha256": registry_sha256,
        "model_selection_sha256": selection_sha256,
        "source_commit": head,
        "last_knowledge_update": history_data.get("latest_knowledge_update"),
        "latest_change_summary": history_data.get("latest_change_summary"),
        "knowledge_history_complete": history_data.get("history_complete") is True,
    }
