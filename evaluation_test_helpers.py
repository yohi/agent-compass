import evaluation


def reseal_with_unavailable_commit(evidence):
    evidence["target_commit"] = "f" * 40
    evidence["observations_sha256"] = evaluation._digest(evidence["observations"])
    if evidence.get("schema_version") == 2:
        evidence["evaluation_id"] = evaluation._version_two_id(
            evidence["evidence_kind"],
            evidence["case_id"],
            evidence["target_commit"],
            evidence["input_sha256"],
            evidence["observations_sha256"],
            evidence["environment"],
        )
    else:
        evidence["evaluation_id"] = evaluation._evaluation_id(
            evidence["case_id"],
            evidence["target_commit"],
            evidence["input_sha256"],
            evidence["observations_sha256"],
            evidence["environment"],
        )
    evidence["evidence_ref"] = "local-evaluation:" + evidence["evaluation_id"]
    evidence["evidence_sha256"] = evaluation._evidence_digest(evidence)
    return evidence
