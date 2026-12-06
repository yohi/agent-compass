"""Build a public static portal from validated canonical registries."""
import argparse
import hashlib
import itertools
import json
from pathlib import Path
import re
import shutil
import subprocess

import agent_exports
import auditor
import compass
import generator
import knowledge_changelog
import model_selection

ROOT = Path(__file__).resolve().parent
ASSETS = ("index.html", "style.css", "app.js", "audit.js")
ID = re.compile(r"[a-z0-9][a-z0-9.-]{0,79}\Z", re.ASCII)


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n",
                    encoding="utf-8")


def bundle_name(harness, model, framework, language):
    parts = [harness, model or "_", framework or "_", language]
    if any(not ID.fullmatch(p) and p != "_" for p in parts):
        raise ValueError("invalid profile component")
    return "__".join(parts) + ".json"


def attribution_commit(repo=ROOT):
    """Return HEAD only when all registry inputs exactly match its tree."""
    dirty = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=all",
         "--", "registry"],
        check=True, capture_output=True, text=True,
    ).stdout
    if dirty:
        return None
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "HEAD^{commit}"],
        check=True, capture_output=True, text=True,
    )
    return result.stdout.strip()


def build(output, *, today_utc=None, strict_history=True):
    source_commit = attribution_commit()
    if source_commit is None and strict_history:
        raise ValueError("strict public build requires registry data from an exact Git tree")
    sources, targets, practices = compass.load_registry()
    data = generator.load_generation(targets, practices)
    rules = auditor.load_rules(practices)
    selection = model_selection.snapshot(model_selection.load(), today_utc)
    if source_commit is not None and attribution_commit() != source_commit:
        if strict_history:
            raise ValueError("registry Git tree changed during strict public build")
        source_commit = None
    history_head = source_commit
    if history_head is None:
        history_head = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "--verify", "HEAD^{commit}"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
    changelog = knowledge_changelog.history(
        ROOT, history_head, strict=strict_history and source_commit is not None,
    )
    if source_commit is None:
        changelog["history_complete"] = False
    output = Path(output)
    # Exclusive directory creation. No cleanup or overwrite of arbitrary paths.
    output.mkdir(exist_ok=False)
    bundles = output / "bundles"
    bundles.mkdir()
    for asset in ASSETS:
        shutil.copyfile(ROOT / "web" / asset, output / asset)
    models = [k for k, v in targets.items() if v["kind"] in {"model", "family"}]
    profiles = {}
    for h, m, f, lang in itertools.product(data["harnesses"], [None, *models],
                                            [None, *data["frameworks"]], ("ja", "en")):
        name = bundle_name(h, m, f, lang)
        docs = generator.generate(sources, targets, practices, data, h, m, f, lang)
        path = bundles / name
        write_json(path, docs)
        profiles["|".join((h, m or "", f or "", lang))] = {
            "path": "bundles/" + name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    metadata = {
        "schema_version": 1,
        "version": re.search(
            r'^version = "([^"]+)"',
            (ROOT / "pyproject.toml").read_text(),
            re.M,
        ).group(1),
        "registry_sha256": generator.registry_digest(sources, targets, practices, data),
        "sources": list(sources.values()),
        "targets": list(targets.values()),
        "practices": list(practices.values()),
        "generation": data,
        "audit": {
            "advisory_line_count": rules["advisory_line_count"],
            "rules": rules["rules"],
            "max_bytes": auditor.MAX_INPUT_BYTES,
            "max_findings": auditor.MAX_FINDINGS,
        },
        "profiles": profiles,
        "model_selection": selection,
    }
    metadata.update(knowledge_changelog.snapshot_metadata(
        changelog,
        metadata["registry_sha256"],
        selection["selection_sha256"],
        source_commit,
    ))
    write_json(output / "data.json", metadata)
    agent_exports.export(output, metadata, changelog=changelog)
    (output / ".nojekyll").touch()
    print(f"Built {len(practices)} practices, {len(sources)} sources, "
          f"{len(targets)} targets and {len(profiles)} generator bundles")
    return metadata


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("_site"))
    parser.add_argument(
        "--allow-incomplete-history",
        action="store_true",
        help="allow a bounded preview when local Git ancestry is shallow or incomplete",
    )
    args = parser.parse_args()
    build(args.output, strict_history=not args.allow_incomplete_history)
