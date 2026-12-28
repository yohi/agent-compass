"""Build a public static portal from validated canonical registries."""
import argparse
import hashlib
import itertools
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import agent_exports
import auditor
import compass
import evaluation
import generator
import knowledge_changelog
import model_selection

ROOT = Path(__file__).resolve().parent
ASSETS = ("index.html", "style.css", "app.js", "audit.js")
ID = re.compile(r"[a-z0-9][a-z0-9.-]{0,79}\Z", re.ASCII)
REGISTRY_INPUTS = (
    "registry/practices.json",
    "registry/sources.json",
    "registry/targets.json",
    "registry/evaluation-cases.json",
    "registry/evaluation-evidence.json",
    "registry/generation.json",
    "registry/model-selection.json",
    "registry/audit.json",
    "registry/discovery.json",
)


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n",
                    encoding="utf-8")


def model_variables_from_environment(environ):
    variables = {}
    for name in agent_exports.PUBLISHED_MODEL_VARIABLES:
        value = environ.get("PAGES_MODEL_" + name, "")
        if isinstance(value, str) and (value := value.strip()):
            variables[name] = value
    return variables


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


def registry_snapshot(repo, commit, destination):
    """Materialize build inputs from one immutable Git commit."""
    repo = Path(repo)
    destination = Path(destination)
    for relative in REGISTRY_INPUTS:
        result = subprocess.run(
            ["git", "-C", str(repo), "show", f"{commit}:{relative}"],
            check=True, capture_output=True,
        )
        path = destination / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(result.stdout)
    return destination


def _load_registry_inputs(root, today_utc, *, git_root=None):
    sources, targets, practices = compass.load_registry(
        root, git_root=Path(root) if git_root is None else git_root
    )
    data = generator.load_generation(targets, practices, root)
    rules = auditor.load_rules(practices, root)
    selection = model_selection.snapshot(model_selection.load(root), today_utc)
    evaluation_cases = evaluation.load_cases(Path(root) / "registry" / "evaluation-cases.json")
    evaluation_evidence = compass.read_json(
        Path(root) / "registry" / "evaluation-evidence.json"
    )
    return (
        sources, targets, practices, data, rules, selection,
        evaluation_cases, evaluation_evidence,
    )


def build(
    output,
    *,
    model_variables=None,
    today_utc=None,
    strict_history=True,
    public_build=False,
):
    if public_build:
        current_day = model_selection._today_utc(None)
        if today_utc is not None and model_selection._today_utc(today_utc) != current_day:
            raise ValueError("public build date must be the current UTC date")
        today_utc = current_day.isoformat()
    source_commit = attribution_commit()
    if source_commit is None and strict_history:
        raise ValueError("strict public build requires registry data from an exact Git tree")
    if source_commit is None:
        sources, targets, practices, data, rules, selection, evaluation_cases, evaluation_evidence = _load_registry_inputs(
            ROOT, today_utc, git_root=ROOT,
        )
    else:
        with tempfile.TemporaryDirectory(prefix="agent-compass-registry-") as temporary:
            registry_root = registry_snapshot(ROOT, source_commit, temporary)
            sources, targets, practices, data, rules, selection, evaluation_cases, evaluation_evidence = _load_registry_inputs(
                registry_root, today_utc, git_root=ROOT,
            )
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
        "evaluation_cases": evaluation_cases["cases"],
        "evaluation_evidence": evaluation_evidence["evaluations"],
    }
    metadata.update(knowledge_changelog.snapshot_metadata(
        changelog,
        metadata["registry_sha256"],
        selection["selection_sha256"],
        source_commit,
    ))
    write_json(output / "data.json", metadata)
    agent_exports.export(
        output,
        metadata,
        changelog=changelog,
        model_variables=model_variables,
    )
    (output / ".nojekyll").touch()
    print(f"Built {len(practices)} practices, {len(sources)} sources, "
          f"{len(targets)} targets and {len(profiles)} generator bundles")
    return metadata


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("_site"))
    parser.add_argument(
        "--today-utc",
        metavar="YYYY-MM-DD",
        help="pin model-selection freshness to this UTC date",
    )
    parser.add_argument(
        "--allow-incomplete-history",
        action="store_true",
        help="allow a bounded preview when local Git ancestry is shallow or incomplete",
    )
    parser.add_argument(
        "--public-build",
        action="store_true",
        help="reject a freshness date other than the current UTC date",
    )
    args = parser.parse_args()
    build(
        args.output,
        model_variables=model_variables_from_environment(os.environ),
        today_utc=args.today_utc,
        strict_history=not args.allow_incomplete_history,
        public_build=args.public_build,
    )
