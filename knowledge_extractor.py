"""Reservation-bound extraction transport; source and responses remain ephemeral."""

import hashlib
import time
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

import knowledge_applicability
import knowledge_pipeline
import knowledge_state
import maintenance
from knowledge_types import canonical, validate_candidate


def call_reserved(store, endpoint, runtime, epoch, work_id, reservation_id,
                  key, enabled, prompt, schema, config, *, now=None):
    """Consume one durable extraction reservation before a fenced provider call."""
    outcome = _call_reserved_outcome(
        store, endpoint, runtime, epoch, work_id, reservation_id,
        key, enabled, prompt, schema, config, now=now,
    )
    return outcome.get("value") if outcome["status"] == "OK" else None


def _call_reserved_outcome(store, endpoint, runtime, epoch, work_id, reservation_id,
                           key, enabled, prompt, schema, config, *, now=None, clock=None):
    if enabled is not True or not isinstance(key, str) or not key:
        return {"status": "FAILED", "code": "other"}
    try:
        head, state = store.load()
        knowledge_state.validate_state(state)
        work = state.get("extraction_work", {}).get(work_id)
        attempt = state["attempts"].get(reservation_id)
        if not isinstance(work, dict) or not isinstance(attempt, dict) \
                or attempt.get("work_id") != work_id \
                or attempt.get("status") != "RESERVED" \
                or attempt.get("kind") != "extractor" \
                or attempt.get("provider") != "google-ai-studio-free-tier" \
                or attempt.get("role") != work["stage"] \
                or config["models"][work["stage"]]["id"] != attempt.get("model"):
            return {"status": "FAILED", "code": "other"}
        blocked = state["budgets"]["extractor"]["blocked"]
        if "all" in blocked or attempt["model"] in blocked:
            return {"status": "FAILED", "code": "other"}
        current = now if now is not None else datetime.now(timezone.utc)
        day = current.astimezone(ZoneInfo("America/Los_Angeles")).date()
        reserved_day = datetime.fromisoformat(attempt["reserved_at"].replace("Z", "+00:00")) \
            .astimezone(ZoneInfo("America/Los_Angeles")).date()
        if day != reserved_day or any(
            other_id != reservation_id and other.get("kind") == "extractor"
            and "work_id" in other and other.get("status") == "CONSUMED"
            and datetime.fromisoformat(other["reserved_at"].replace("Z", "+00:00"))
                .astimezone(ZoneInfo("America/Los_Angeles")).date() == day
            for other_id, other in state["attempts"].items()
        ):
            return {"status": "FAILED", "code": "other"}
        attempt["status"] = "CONSUMED"
        fenced = knowledge_pipeline._FencedStore(store, endpoint, epoch, runtime)
        fenced.commit(head, state)
        _, confirmed = store.load()
        if confirmed["attempts"].get(reservation_id) != attempt:
            return {"status": "FAILED", "code": "other"}
        send = maintenance._prepare_model_transport(
            attempt["model"], key, prompt, schema, config,
        )
        def safe_send():
            try:
                send_time = _completion_time(clock, current)
                if send_time.astimezone(ZoneInfo("America/Los_Angeles")).date() != reserved_day:
                    return {"status": "DAY_ROLLOVER"}
                return {"status": "OK", "value": send()}
            except HTTPError as exc:
                code = f"http_{exc.code}" if exc.code in {401, 403, 404, 429, 503} else "other"
                return {"status": "FAILED", "code": code}
            except OSError:
                return {"status": "FAILED", "code": "network"}
            except (ValueError, TypeError):
                return {"status": "FAILED", "code": "schema"}
            except Exception:
                return {"status": "FAILED", "code": "other"}
        result = knowledge_pipeline.execute_fenced_effect(
            endpoint, expected_epoch=epoch, operation="inference",
            runtime=runtime, effect=safe_send,
        )
        if result.get("status") != "COMPLETED":
            return {"status": "FENCE"}
        return result["value"]
    except Exception:
        return {"status": "FAILED", "code": "other"}


def convert_candidates(archive, source, content, practices, registry_hash, checked_at,
                       *, targets, chunk_end):
    """Convert validated archive proposals, verifying offsets against the full source."""
    if not isinstance(archive, dict) or not isinstance(content, str) \
            or archive.get("source_id") != source.get("id") \
            or archive.get("source_url") != source.get("url") \
            or archive.get("adoption_status") != "UNADOPTED":
        raise ValueError("extractor_archive")
    source_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
    start = archive.get("chunk_cursor")
    if archive.get("source_sha256") != source_hash or type(start) is not int \
            or type(chunk_end) is not int or not 0 <= start < chunk_end <= len(content):
        raise ValueError("extractor_snapshot")
    output = []
    for item in archive["proposals"]:
        locator = item["evidence_locator"]
        offset, length = locator["chunk_char_offset"], locator["quote_length"]
        if type(offset) is not int or type(length) is not int or offset < 0 or length <= 0:
            raise ValueError("extractor_locator")
        absolute = start + offset
        end = absolute + length
        if end > chunk_end:
            raise ValueError("extractor_locator")
        excerpt = content[absolute:end]
        digest = hashlib.sha256(excerpt.encode("utf-8")).hexdigest()
        if digest != locator["quote_sha256"]:
            raise ValueError("extractor_locator")
        proposed = item["proposed"]
        target = proposed["target"]
        action = item["action"]
        kind = {"add": "PRACTICE_ADD", "amend": "PRACTICE_UPDATE",
                "deprecate": "PRACTICE_RETIRE", "supersede": "PRACTICE_RETIRE"}[action]
        pid = item["practice_id"]
        old = practices.get(pid) if pid else None
        if action != "add" and (not isinstance(old, dict)
                or source["id"] not in old.get("evidence", [])
                or old.get("target") != target):
            raise ValueError("extractor_prior_record")
        applicability = old if kind == "PRACTICE_RETIRE" else proposed
        if target not in targets or not knowledge_applicability.permits(
                source, target, targets, excerpt, applicability["scope"],
                applicability["en"], applicability.get("ja", ""),
        ):
            raise ValueError("extractor_applicability")
        changes = {key: proposed[key] for key in ("category", "status", "en", "ja", "scope")}
        if action == "add":
            # "candidate" is the legacy archive status, not an admissible
            # registry status. This remains an unadopted, conditional proposal.
            changes["status"] = "conditional"
        elif kind == "PRACTICE_RETIRE":
            changes = {"status": proposed["status"]}
        if pid:
            changes["practice_id"] = pid
        evidence = [{
            "source_id": source["id"], "source_sha256": source_hash,
            "locator": {"unit": "unicode-codepoint", "start": absolute, "end": end,
                        "excerpt_sha256": digest},
        }]
        prior = hashlib.sha256(canonical(old)).hexdigest() if old is not None else None
        identity = hashlib.sha256(canonical({
            "source_id": source["id"], "source_sha256": source_hash,
            "type": kind, "target": target, "evidence": evidence,
            "proposed": changes, "expected_record_digest": prior,
        })).hexdigest()
        candidate = {
            "schema_version": 1, "candidate_id": identity, "revision": 1,
            "type": kind, "operation_kind": "SEMANTIC", "target": target,
            "source_id": source["id"], "source_sha256": source_hash,
            "evidence": evidence, "proposed": changes, "expected_record_digest": prior,
            "dependencies": [], "risk": "LOW", "state": "EXTRACTED",
            "attempts": {"extraction": 0, "curation": 0, "recovery": 0, "revision": 0, "evidence": 0},
            "provenance": {
                "origin": "gemini-extractor",
                "source_snapshot": {"sha256": source_hash, "chunk": {"start": start, "end": chunk_end}},
                "registry_sha256": registry_hash, "checked_at": checked_at,
                "model_route": {"provider": "google-ai-studio-free-tier", "model": archive["model"]},
                "parent_revision_digest": None,
            },
        }
        output.append(validate_candidate(candidate))
    return output


def _record_failure(store, fenced, source_id, work_id, reservation_id, stage,
                    code, day, now, config):
    head, updated = store.load()
    progress = updated["extraction_progress"][source_id]
    if progress["work_id"] != work_id or progress["reservation_id"] != reservation_id:
        return
    updated["attempts"][reservation_id]["status"] = "FINISHED"
    updated["budgets"]["extractor"]["last_request"] = max(
        updated["budgets"]["extractor"]["last_request"],
        (_microseconds(now) + 999_999) // 1_000_000,
    )
    previous = progress["failure"]
    count = 2 if previous is not None and previous["stage"] == stage \
        and previous["day"] == day and previous["code"] == code else 1
    progress["failure"] = {"code": code, "day": day, "time": _microseconds(now),
                           "stage": stage, "count": count, "reservation_id": reservation_id}
    if code in {"http_401", "http_403", "http_429"}:
        block = "all" if code in {"http_401", "http_403"} else config["models"][stage]["id"]
        if block not in updated["budgets"]["extractor"]["blocked"]:
            updated["budgets"]["extractor"]["blocked"].append(block)
    if stage == "analyze" and (code == "http_404" or code == "http_503" and count == 2):
        progress.update(stage="alternate", work_id=None, reservation_id=None, next_cursor=None)
    fenced.commit(head, updated)


def _microseconds(value):
    delta = value.astimezone(timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def _completion_time(clock, started):
    value = clock() if callable(clock) else started
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None \
            or value < started:
        raise ValueError("extractor_clock_regression")
    return value


def extract_observation(store, endpoint, runtime, epoch, source, content, targets,
                        practices, registry_hash, key, enabled, config, now, *, clock=None,
                        wait=None):
    """Advance at most one reserved stage for one verified source snapshot."""
    if enabled is not True or not isinstance(key, str) or not key:
        return {"status": "DISABLED", "candidates": []}
    fenced = knowledge_pipeline._FencedStore(store, endpoint, epoch, runtime)
    try:
        source_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        head, state = store.load()
        progress = knowledge_state.begin_extraction(state, source["id"], source_hash)
        if progress is None:
            return {"status": "HELD", "candidates": []}
        if progress["status"] == "COMPLETE":
            return {"status": "COMPLETE", "candidates": []}
        cursor, stage = progress["cursor"], progress["stage"]
        day = now.astimezone(ZoneInfo("America/Los_Angeles")).date().isoformat()
        failure = progress["failure"]
        if failure is not None and failure["day"] == day and failure["stage"] == stage:
            if failure["code"] != "http_503" or failure["count"] != 1 \
                    or _microseconds(now) - failure["time"] < 30_000_000:
                return {"status": "FAILED", "candidates": []}
        row = {"identity": maintenance.identity(source, source_hash), "fingerprint": source_hash,
               "cursor": cursor, "origin": "initial"}
        prompt, excerpt, truncated, chunk_end = maintenance.make_prompt(
            source, content, row, practices, config, stage == "classify",
            allowed_targets=sorted(targets) if stage != "classify" else None,
        )
        if progress["next_cursor"] not in (None, chunk_end):
            saved_work = state["extraction_work"].get(progress["work_id"])
            saved_end = saved_work.get("chunk_end") if isinstance(saved_work, dict) else None
            if type(saved_end) is int and saved_end <= chunk_end:
                prompt, excerpt, _, chunk_end = maintenance.make_prompt(
                    source, content[:saved_end], row, practices, config,
                    stage == "classify",
                    allowed_targets=sorted(targets) if stage != "classify" else None,
                )
                truncated = truncated or saved_end < len(content)
        work_id = knowledge_state.register_extraction_work(
            state, source["id"], source_hash, cursor, chunk_end, stage,
        )
        reservation_id = progress["reservation_id"]
        prior = state["attempts"].get(reservation_id)
        if isinstance(prior, dict) and prior.get("work_id") == work_id \
                and prior.get("status") == "CONSUMED" \
                and (failure is None or failure["reservation_id"] != reservation_id):
            reserved_at = datetime.fromisoformat(prior["reserved_at"].replace("Z", "+00:00"))
            if reserved_at.astimezone(ZoneInfo("America/Los_Angeles")).date().isoformat() == day:
                return {"status": "FAILED", "candidates": []}
        prior_day = datetime.fromisoformat(prior["reserved_at"].replace("Z", "+00:00")) \
            .astimezone(ZoneInfo("America/Los_Angeles")).date().isoformat() \
            if isinstance(prior, dict) else None
        if isinstance(prior, dict) and prior.get("status") == "RESERVED" and prior_day == day:
            blocked = state["budgets"]["extractor"]["blocked"]
            if "all" in blocked or config["models"][stage]["id"] in blocked:
                return {"status": "WAIT_QUOTA", "candidates": []}
            reserved_seconds = int(datetime.fromisoformat(
                prior["reserved_at"].replace("Z", "+00:00"),
            ).timestamp())
            latest = state["budgets"]["extractor"]["last_request"]
            if latest > reserved_seconds \
                    and now.timestamp() - latest < config["min_interval_seconds"] + 1:
                return {"status": "WAIT_QUOTA", "candidates": []}
        if not isinstance(prior, dict) or prior.get("work_id") != work_id \
                or prior.get("status") != "RESERVED" or prior_day != day:
            result = knowledge_state.reserve(state, work_id, {
                "kind": "extractor", "provider": "google-ai-studio-free-tier",
                "role": stage, "model": config["models"][stage]["id"],
                "role_limit": config["models"][stage]["daily_limit"],
                "min_interval_seconds": config["min_interval_seconds"],
            }, now)
            if result["status"] != "RESERVED":
                return {"status": "WAIT_QUOTA", "candidates": []}
            reservation_id = result["reservation_id"]
        progress.update(work_id=work_id, reservation_id=reservation_id, next_cursor=chunk_end)
        fenced.commit(head, state)
        outcome = _call_reserved_outcome(
            store, endpoint, runtime, epoch, work_id, reservation_id, key, enabled,
            prompt, maintenance.CLASS_SCHEMA if stage == "classify" else maintenance.ANALYSIS_SCHEMA,
            config, now=now, clock=clock,
        )
        if outcome["status"] == "DAY_ROLLOVER":
            return {"status": "WAIT_QUOTA", "candidates": []}
        if outcome["status"] == "FENCE":
            return {"status": "FAILED", "candidates": []}
        if outcome["status"] != "OK":
            completed_at = _completion_time(clock, now)
            _record_failure(store, fenced, source["id"], work_id, reservation_id,
                            stage, outcome["code"], day, completed_at, config)
            if outcome["code"] == "http_503":
                _, failed_state = store.load()
                failure = failed_state["extraction_progress"][source["id"]]["failure"]
                if failure["reservation_id"] == reservation_id and failure["count"] == 1:
                    (wait if callable(wait) else time.sleep)(30)
                    retry_at = _completion_time(clock, completed_at) if callable(clock) \
                        else completed_at + timedelta(seconds=30)
                    if retry_at.astimezone(ZoneInfo("America/Los_Angeles")).date().isoformat() == day:
                        return extract_observation(
                            store, endpoint, runtime, epoch, source, content, targets,
                            practices, registry_hash, key, enabled, config, retry_at,
                            clock=clock, wait=wait,
                        )
            return {"status": "FAILED", "candidates": []}
        value = outcome["value"]
        candidates = []
        try:
            if stage == "classify":
                decision = maintenance.classify(value)
            else:
                archive = maintenance.validate_proposals(
                    value, source, row, practices, excerpt, config, config["models"][stage]["id"],
                    truncated, targets=targets,
                )
                candidates = convert_candidates(
                    archive, source, content, practices, registry_hash,
                    now.astimezone(knowledge_state.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    targets=targets, chunk_end=chunk_end,
                )
                decision = "no_action"
        except (ValueError, TypeError, KeyError, IndexError, UnicodeError):
            _record_failure(store, fenced, source["id"], work_id, reservation_id,
                            stage, "schema", day, _completion_time(clock, now), config)
            return {"status": "FAILED", "candidates": []}
        head, updated = store.load()
        progress = updated["extraction_progress"][source["id"]]
        if progress["work_id"] != work_id or progress["reservation_id"] != reservation_id \
                or updated["attempts"][reservation_id]["status"] != "CONSUMED":
            return {"status": "HELD", "candidates": []}
        updated["attempts"][reservation_id]["status"] = "FINISHED"
        completed_at = _completion_time(clock, now)
        updated["budgets"]["extractor"]["last_request"] = max(
            updated["budgets"]["extractor"]["last_request"],
            (_microseconds(completed_at) + 999_999) // 1_000_000,
        )
        added = []
        for candidate in candidates:
            if candidate["candidate_id"] not in updated["candidates"]:
                updated["candidates"][candidate["candidate_id"]] = candidate
                added.append(candidate)
        if decision in {"analyze", "complex"}:
            progress.update(stage=decision, work_id=None, reservation_id=None, next_cursor=None, failure=None)
        else:
            finished = chunk_end == len(content)
            disposition = "NO_ACTION" if stage == "classify" else \
                "CANDIDATES" if candidates else "NO_PROPOSAL"
            updated["extraction_work"][work_id].update(
                disposition=disposition, completed_reservation=reservation_id,
            )
            progress.update(cursor=chunk_end, stage="done" if finished else "classify",
                            status="COMPLETE" if finished else "PENDING",
                            work_id=None, reservation_id=None, next_cursor=None, failure=None,
                            completed={"work_id": work_id, "reservation_id": reservation_id,
                                       "disposition": disposition, "chunk_end": chunk_end})
        fenced.commit(head, updated)
        return {"status": "COMPLETE" if progress["status"] == "COMPLETE" else "CONTINUE",
                "candidates": added}
    except Exception:
        return {"status": "FAILED", "candidates": []}
