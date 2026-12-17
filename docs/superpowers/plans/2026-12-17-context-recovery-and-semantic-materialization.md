# Context Recovery and Semantic Materialization Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Human Owner の実装承認がある場合に限る。レビューは必要性に応じ限定し、各Taskの独立レビューを自動的に要求しない。

**Goal:** Issue #68・#72の確認済み阻害を限定是正し、正当なSemantic Componentを既存Batch準備経路まで進める。全HOLD解消や特定の実Candidate強制採択は目的としない。

**Architecture:** B案。既存maintenance → curateの二段構成において観測と効果適用を分離する。既存CandidateのEvidence再構築と依存グループの公平な選択を共通予算内で行い、正規Receipt認証後に現行RegistryでMaterializationする。State schema、権限境界、Publicationは維持する。

**Tech Stack:** Python 3.12（既存CI）、unittest、既存GitHub Actions/REST adapter、Git、既存typed Candidate/Receipt/Batch contracts。新規依存なし。

**Spec:** `docs/superpowers/specs/2026-12-17-context-recovery-and-semantic-materialization-design.md`（Human Owner承認済みの原本、SHA-256 `ff94699b413c70e465674be86ad69cc168886f34d2bd886d45563fa70e8a3032`、27,153 bytes）。原本内の承認待ち表記は作成時点の記録。承認は後続チャットの明示承認による。原本を無断改変しない。

**Identity:** `AGENT_COMPASS_CONTEXT_RECOVERY_AND_SEMANTIC_MATERIALIZATION` / `yohi/agent-compass` / #68・#72 / #51全体受入。

**Plan status:** PLAN_PROPOSED / HUMAN_OWNER_IMPLEMENTATION_APPROVAL_PENDING. 現在は計画作成のみ。以下のチェックボックス・コマンドは将来の実行指示であり、この計画作成時に実行していない。

## Global Constraints

- 設計基準master `665bd8c16aceb9ab5771d44d0c168c693c83d4fe`、観測State `5a232a662132266e208d132754d734f9fdbe3c9a`（固定証拠）。実装時のlive refsは別に取得する。master/Stateの変化を自動的に旧証拠の改変や設計の全面やり直しに結び付けない。
- Control/live master/workflow/epoch、authority、CAS、single-writer、Trusted CI、canonical merge、Publication settlementは既存契約のまま。疑義のあるMutationはfail-closed。既存active BATCHEDは専用経路のみ。
- Candidate ID、revision、Evidence locator/digest、reservation ID、receipt SHA、依存先を上書き・再利用・捏造しない。旧Receiptは既存互換性/historical accounting規則のみ。未認証・競合効果、重複推論/消費、refund/reset禁止。
- 通常revalidation最大10 slots、nonurgent保護枠2、既存protective優先・抽出再開規則、同一Runの通常Fetchは1 Sourceにつき最大1回。curateによる追加通常Fetchなし。
- Discoveryの既存 `knowledge_batch.MAX_BATCH_CANDIDATES`、linked page最大10、linked page総量32 MiB、Context抜粋予算等を共有。Recovery用別枠なし。Handoff schema1、最大100 Candidate、32 MiB、既存optional snapshot上限（32件）を保持。完全なEvidenceの切り詰め・hash偽装禁止。
- 無料Provider限定、paid fallback禁止、Curator日次30/月次300（現行runtime値）、Extractor既存上限。quota_unknown時の既存規則を維持。試験は偽Provider/Endpointで実施し、実LLM・live APIへの書込みをしない。
- Source URL/Host/redirect/サイズ制約を維持。外部取得データはuntrusted。生本文・生例外・秘密・認証ヘッダを成果物やログに追加しない。証拠原本がない場合は再現不能を明記する。
- PR #74 Batch `934e4aeb03970d2394b1498432b62e4025b2f4cb5c6baa8859eae1c2677db75a` のPUBLISHEDおよび旧Merge `e69d8e1d057c206d9e5087df8896af879cf60728` とHistorical Evidence保持。旧Batchの再Dispatch・再Mergeなし。
- 非目標: 新Queue/Stage/schema、#42一般stale recovery、#64 Scheduler/Quota、#69 Lifecycle、#71 Sonar全体、#66評価、#70 Legacy、#52 Advisory、Publication再設計。Workflow、Control、Secrets、Variables、Provider設定、既存State/adoption/ledger、Pages/Health、共有Release基盤は変更対象外。
- 実装、ローカルCommit、Push、PR作成、Merge、本番Dispatch、Issue更新、環境変更は明示承認範囲のみ。今回の承認は設計まで。実装承認後も、別途許可されなければローカル変更・検証までで止める。CI確認は既存PR作成/Pushが承認された場合に限る。
- 原則1 PR。Taskごとのテストと論理差分を分離するが、Commit/PR/独立レビューを増やすこと自体を目的にしない。原因再現が不可能な部分は限定して保留し、安全な独立部分を進める。AC-01〜09の未達を成功扱いしない。

## Review Focus

以下は追加レビューTaskではなく、実装時に同じテストサイクルへ組み込む失敗モード。

1. 既存不確定Receiptと同じcohortに属する新しいCandidate ID — 新IDでも効果の再stagingを許可しない（Task 1）。
2. 同一Sourceが通常再観測・Extractor・複数依存groupから要求される — 予算と通常Fetchの一意性、protective/nonurgent保護を維持（Task 1）。
3. 優先再開の先頭groupがoversize/blocked、毎回新規候補が現れる — 有効な他groupにも有限の固定集合で機会がある（Task 2）。
4. Handoff容量境界で親だけ収まり子が収まらない、あるいは古いattemptのContext — 部分採択・cross-run再利用なし、独立groupの進展を妨げない（Task 3）。
5. Materializationの途中でRegistry更新後に子のScope検証が失敗する／例外にuntrusted本文が含まれる — 部分ファイル/Registryの漏出なし、独立有効componentは成功、理由はallowlistのみ（Task 4）。

## File map

| ファイル | 役割 / 変更条件 |
|---|---|
| `knowledge_pipeline.py` | Task 1: 観測選択と効果guard、Task 2: saved work/Discovery連携、Task 5: 既存batch経路統合。`run` / `_select_resume_sources` / `_batch_context` の既存契約維持 |
| `knowledge_github.py` | Task 2: `build_providers` 内 `discover_candidates`・`_select_dependency_closed_candidates`、Task 3: `_scope_handoff_binding` / `_fit_handoff_payload` と現行handoff CLI |
| `knowledge_domains.py`, `knowledge_batch.py`, `registration.py` | Task 4: `plan_registration` / `_registration_target_excerpt` / `plan_batch` / `registration.plan`。根因で必要と判明したファイルのみ |
| `knowledge_curator.py`, `knowledge_state.py` | 原則変更しない。再現された正規契約不整合に限り、承認範囲内で最小変更。認証/状態モデル変更は別判断 |
| `tests/test_knowledge_pipeline.py`, `tests/test_knowledge_github.py` | 観測・回復・handoff・統合テスト |
| `tests/test_knowledge_domains.py`, `tests/test_knowledge_batch.py`, `tests/test_registration.py` | 有効/不正component・診断・原子性 |
| `tests/test_knowledge_curator.py`, `tests/test_knowledge_state.py`, `tests/test_knowledge_cutover.py` | 認証・State・Control既存回帰（必要な追加テストのみ） |
| `docs/KNOWLEDGE_PIPELINE.md` | 実際に変更された動作・診断契約のみ追記 |

新規fixtureは必要な場合に限り `tests/fixtures/knowledge-recovery/` に最小のsynthetic JSONを配置する。既存fixture/helper優先。原本の取得元、exact hash、synthetic区分を記録し、raw source本文や秘密をコミットしない。設計書と本計画のrepo配置・保存は明示承認時のみ。

## Task 0 — 固定証拠と実装開始条件 / reproduction triage

**Files:** 読取のみ: `AGENTS.md`, spec, plan, #68/#72, `knowledge_pipeline.py`, `knowledge_github.py`, `knowledge_domains.py`, `knowledge_batch.py`, `registration.py`, 既存tests。ローカル実行記録は追跡対象外の隔離ディレクトリ。

**Interfaces:** Consumes spec §2, §4, §8.1。Produces 固定baseline identity、各Candidateの証拠利用可否とreproduction結果、Task 1〜4の有効な最小対象。状態は `CONFIRMED_DEFECT`, `VALID_REJECTION`, `INSUFFICIENT_EVIDENCE`, `NOT_REPRODUCED`。

- [ ] **Step 1: 承認と隔離。** Human Ownerが許可した操作（実装/Commit/Push/PR）を明示し、`superpowers:using-git-worktrees` で隔離環境を確保。既存作業木を上書きしない。`git status --short`、`git rev-parse HEAD`、`git worktree list`、`git ls-remote origin refs/heads/master refs/heads/knowledge-state/v1`、OPEN PR、実行中/queued writerを読み取る。実環境を変更しない。baselineから差異がある場合は関連差分を確認し、互換なら継続、範囲変更が必要なら停止。
- [ ] **Step 2: 原本固定。** 設計書hashを検証。観測Run 49242831438 / 49563093663 / 49757243676 / 49943143562、spec §2.2の6 Candidate、対応AttemptとReceipt、旧PUBLISHED Batchを固定refsから取得。必要な情報だけローカルに保持し、全長ID・digest・取得可否を記録。過去Handoffの原本がない場合は `INSUFFICIENT_EVIDENCE`。現在のWeb本文を当時の証拠に代用しない。
- [ ] **Step 3: baseline実行。** `python compass.py validate`、`python compass.py render --check`、`python -m unittest discover -s tests -v`。既存CI定義を読んでNode等の既存追加検証も実施。実行件数・失敗内容を保存。失敗が既存か今回の変更かを区別する。隔離テストで外部書込みや実推論が起きないことを確認。
- [ ] **Step 4: 4件の拒否境界を特定。** spec §2.2 後半4件（2単独・依存pair）について Candidate/Receipt認証、assessment、exact source/registration snapshot、`_registration_target_excerpt`、`registration.plan`、依存順序、write scopeを順に検査。原本が足りるものはexact fixture、足りないものは分岐をsynthetic fixtureで試す。具体的な例外は隔離試験内でのみ扱い、公開理由は固定コード化。各件の分類と根拠を出す。未確定な原因をfix対象として確定しない。

**Gate:** 本番の未認証効果等の重大問題を発見した場合は当該Mutationを停止条件として報告。証拠不足だけでTask 1〜3を停止しない。設計上の根因を仮定した製品変更はまだ行わない。

## Task 1 — 観測選択とMaintenance効果guardの分離 (#68-A)

**Files:** Modify `knowledge_pipeline.py`; Test `tests/test_knowledge_pipeline.py` (`KnowledgePipelineTests`)。

**Interfaces:** Consumes `run(mode, store, providers, endpoint, clock, *, stage=...)` の現行内部契約、`_select_resume_sources(due, extraction_pending, candidate_groups, eligible, blocked, today)` → `(selected, deferred)`、現行 `recover_maintenance_receipt_for_candidate` status。Produces 別々の通常観測可否/効果保護判定と既存summary。実装内部名は裁量、外部provider/State契約を追加しない。

- [ ] **Step 1: REDテストを書く。** 既存 `PipelineEndpoint`, `ReceiptPipelineEndpoint`, `CountingStore` と stale maintenanceテストのfixtureを再利用し、以下のテストを追加する。statusだけを捏造して認証済みに見せない。mockは判定境界に置き、許可済み効果と呼出回数を検証する。
  - `test_mixed_stale_unavailable_due_sources_allow_safe_observation`: 選択10 Sourceが各々STALE_MASTER+UNAVAILABLE混在。通常fetchが1件以上かつ10以下、同一sourceのfetch回数<=1、再構築可能な完全groupのbindingあり。maintainerによる不確定cohortへの新規attestation/再適用は0。
  - `test_observation_does_not_reissue_uncertain_maintenance_cohort`: UNAVAILABLE/MISSING/UNAUTHENTICATED/PENDING_ATTESTATION/CONFLICTおよびBATCHEDをsubTest。新IDの同一cohortでもattest・effect・stagingが0。unrelated eligible Semantic観測は進む。CONFLICT時に安全なreadが許可されない場合はHOLD。
  - `test_observation_preserves_protected_slots_and_fetch_dedup`: 同一sourceをroutine、pending extraction、複数groupが要求。10枠、nonurgent2（候補が存在する条件）、protective優先、既存抽出再開規則を検証。ineligible/redirect失敗は有効Context化せず、独立eligible groupは選択可能。
  - `test_authenticated_maintenance_reuse_and_active_batch_fence_preserved`: 正規AUTHENTICATEDは再取得不要ならskipし既存回復を維持。BATCHED/active gateに新観測を混入させない。旧STALE_MASTERのみの合法再観測テストを維持。
- [ ] **Step 2: RED確認。** `python -m unittest discover -s tests -p 'test_knowledge_pipeline.py' -v`。新しいmixed fixtureのfetch0等の既存不具合を確認。既に成立する安全性テストはbaseline PASSでも正常。fixture設定ミスでの失敗を根因扱いしない。
- [ ] **Step 3: 最小変更。** `run` のL2413–2459、2487–2491で観測skip集合と効果保護を分け、`_select_resume_sources` に渡すblockedを観測不許可に限定。L2528–2598の`maintainer`呼出・staging直前に保護されたcohort/effectのguardを置き、同一IDだけでなく既存のcohort/operation/observation identityを照合。排除を証明できなければ当該sourceのMaintenance効果は保留し、safe Semantic contextのみ進める。正規STALE_MASTER/FAILED_STEP再開、既存 `_recover_ready_maintenance`、Fenceは保持。fetch budgetを増やさない。
- [ ] **Step 4: GREENと回帰。** 上記unittestを再実行。`test_stale_maintenance_same_day_observation_reaches_maintainer`、`test_stale_maintenance_resume_does_not_suppress_pending_extraction`、`test_multi_source_recovery_round_trips_handoff_without_curate_fetch`、`test_ready_maintenance_resume_with_pending_extraction_does_not_evict_due_source` 等を維持。副作用の呼出回数、State差分、選択/skip理由を記録。

**Deliverable:** AC-01/02の再現と最小修正。Task 1だけで安全な通常Fetchが成立すること。Commitは明示承認時のみ（対象パス限定、例 `fix: separate source observation from maintenance effects`）。

## Task 2 — 既存Discovery Candidateの有界な優先回復 (#68-B)

**Files:** Modify `knowledge_github.py`, 必要最小限 `knowledge_pipeline.py`; Test `tests/test_knowledge_github.py`, `tests/test_knowledge_pipeline.py`, `tests/test_knowledge_curator.py`（回帰）。

**Interfaces:** Consumes 現行 `build_providers(endpoint, *, env=None)` の `discover_candidates(snapshot, today)` → list、`snapshot['context']`、stateのcandidate/attempt、`_select_dependency_closed_candidates(candidates, limit)` → list、既存 `validate_candidate`, `revision_digest`, `_reobservation_digest`。Produces 同一のtyped listおよび `context['candidate_contexts']`。必要ならsaved候補とpriorityを既存内部adapterの明示引数で渡す（提案: `discover_candidates(snapshot, today, *, resume_candidates=())`、既存2引数呼出互換）。他のmock/providerは明示更新し、TypeErrorを捕捉して同じfetchを再実行しない。State schema不変。

- [ ] **Step 1: REDテストを書く。** `GitHubPipelineEndpointTests` の `test_discovery_provider_supplies_verified_excerpt_to_curator_context` 等のfixtureを拡張する。
  - `test_discovery_resumes_saved_registration_types_before_new_work`: 3 registration typesの既存VALIDATED/RECOVERABLE+RESERVEDとCURATED/READY+CONSUMEDを混在。現行index/target/evidence完全一致時に優先再開し、同じID・Evidence・revisionを保持、terminal/MERGEDと専用BATCHEDは一般選択に入らない。
  - `test_registration_resume_shares_discovery_budget_and_rotates_groups`: 固定eligible集合を連続UTC日付で実行。同一日/attempt条件で選択が決定的、全体候補数<=MAX_BATCH_CANDIDATES、linked fetch<=10、linked bytes<=32*1024*1024。先頭oversize/blockedを除いて他groupを試す。高優先が残り続けても有効な低優先group/new groupが収まる条件では機会がある。全groupサイズが上限以下の固定集合で、循環期間をテストで明示し各groupの選択を観測。
  - `test_registration_resume_rejects_changed_evidence_and_untrusted_url`: index消失、observed identity消失、URL/redirect不許可、source hash/locator mismatch、scope changeで旧bindingなし、任意URLへのfetchなし、旧State/receipt保持。新しい証拠は別の正規Candidate生成のみ。
  - `test_registration_resume_authenticates_existing_receipt_without_new_inference`: maintenance→curateの連続fixtureで既存正規Receiptを認証、RESERVED→CONSUMEDは1回、再試行でprovider追加呼出0。CONSUMED再開で重複消費0、pending/changed/invalidは既存rulesに従いHOLD。quota_unknown時のreceipt-only既存規則も維持。
- [ ] **Step 2: RED確認。** `python -m unittest discover -s tests -p 'test_knowledge_github.py' -v` と `python -m unittest discover -s tests -p 'test_knowledge_pipeline.py' -v`。saved候補が通常resume groupから除外され新規選択に依存する問題を再現。既存テストが示す設計上の意図的HOLDを失敗扱いしない。
- [ ] **Step 3: Saved候補を選ぶ。** `knowledge_pipeline.run` の既存State読取結果から registration typesかつ正規resume可能な状態の候補を集める。reservation/consumed receiptの整合に必要な情報は既存attempt rowに基づく。候補の優先性は認証の代替ではない。`discover_candidates` の新規候補と共有する選択入力を構築する。active BATCHEDは専用経路に残す。
- [ ] **Step 4: 観測と公平性。** `knowledge_github.build_providers` 内のDiscoveryで現行index観測を1回行い、saved/newのdependency-closed groupを重複排除して選択。設計§7.1の優先順（CURATED/READY、RESERVED、その他未完了、新規）を初期順とし、クラス内stable ID順の日付回転およびクラス間の日付回転を使う。完全groupを収容できない場合はスキップし残余枠を探索。新規groupが安全に収まる場合の機会を残す。既存の候補上限、linked page/bytes/抜粋予算をsaved/newで共有し、URL cacheを同一Runで共有。厳密なgroup選択方式は上記テストで固定し、新しい永続cursorは作らない。
- [ ] **Step 5: Exact bindingを形成。** 現行Discovery index/observed identityから許可を確認したpageのみ取得。saved rowのEvidence ID、source SHA、locator/excerpt SHA、target snapshot、revision/reobservation digestを完全照合し、同一候補のbindingを既存formatで返す。異なるEvidenceは旧IDに結び付けず、既存historical/revalidation規則が適用できる場合のみ正規経路へ。依存の実在と完全性を維持。`_dependency_closed_discoveries` によるState admissionを迂回しない。
- [ ] **Step 6: GREEN。** Step 2の2suiteと `python -m unittest discover -s tests -p 'test_knowledge_curator.py' -v`。既存 `test_candidate_cap_selects_dependency_closed_components_and_keeps_unrelated_work`、`test_discovery_persists_only_dependency_closed_candidates_and_resumes_with_parent`、`test_attested_resume_zero_calls`、historical settlementテストを維持。正規新規推論は既存Quota内のみ。

**Deliverable:** AC-03/04の回復・公平性・認証。固定証拠の再取得不能は理由付きHOLDでよい。Commitは明示承認時のみ（例 `fix: prioritize evidence-bound discovery recovery`）。

## Task 3 — Handoffの完全性と容量境界（条件付き最小修正）

**Files:** Test `tests/test_knowledge_github.py`, `tests/test_knowledge_pipeline.py`; Modify `knowledge_github.py` のみ、再現で必要性が確認された場合。

**Interfaces:** Consumes Task 2の候補選択結果とscoped Context、既存 `_scope_handoff_binding(candidate, binding) -> dict`, `_fit_handoff_payload(payload, expansion_snapshots=None) -> dict`, `_read_candidate_handoff(path, context, runtime) -> dict`。Produces 既存schema1 payload、same-run identity、`handoff_holds`。優先順伝達が必要な場合の提案: `_fit_handoff_payload(payload, expansion_snapshots=None, *, candidate_groups=None)`、`candidate_groups`はTask 2の選択順に並んだID tuple列、payload外の内部情報。旧呼出は互換。

- [ ] **Step 1: 容量・完全性テストを書く。** `test_registration_handoff_keeps_all_mandatory_target_snapshots`（3 type、exact target URLとsource ID両方をround-trip、digest同一、optionalは余裕内のみ）、`test_handoff_capacity_defers_incomplete_component_without_starving_independent`（親子を一緒に収容できない容量、別の有効groupは収容、部分groupを有効扱いしない）、`test_handoff_resume_rejects_wrong_attempt_master_epoch_and_evidence`（既存identity検証とtamper拒否、旧attempt読込失敗、rawデータ漏洩なし）。max100候補、32MiB、optional snapshot 32件を超えない。容量条件のテストは既存定数をmockする方法を使用し、製品上限を変更しない。
- [ ] **Step 2: 実行。** `python -m unittest discover -s tests -p 'test_knowledge_github.py' -v` と pipeline suite。既存の `test_handoff_expansion_preserves_required_registration_snapshot`、`test_candidate_handoff_is_temp_scoped_and_bound_to_exact_run` を確認。全てPASSなら実装変更不要、追加テストのみまたは既存coverageで十分と記録。
- [ ] **Step 3: 必要な場合だけ修正。** L4745–4831で検証済みselected_contextsを収集し、優先groupが揃わないときにmandatory bindingを部分的に有効扱いしない。fitはgroup単位に試し、超過ならそのgroupを除いて残余枠で次groupへ。mandatory全部のfit後にのみoptional expansion。`_validate_handoff_binding` と厳密なcanonical JSON、O_NOFOLLOW、同一Run/attempt/master/workflow/epoch/context/policy検証を保持。raw contextの永続化なし。BATCHED専用処理を変えない。
- [ ] **Step 4: GREENまたはNO_CHANGE_REQUIRED。** Step 2のコマンド、same-run maintenance→curateで追加通常Fetch 0、complete bindingのみが正規評価へ進むことを記録。生本文を削ってdigestを改変しない。

**Deliverable:** AC-03/04/09のhandoff側保証。実測では容量障害未観測のため、変更必要性はテストに依存する。Commitは明示承認時のみ。

## Task 4 — Materializationの根因限定修正と診断 (#72)

**Files:** Task 0の確定根因に対応する `knowledge_domains.py`, `knowledge_batch.py`, `registration.py`（必要ファイルのみ）。Tests: `tests/test_knowledge_domains.py`, `tests/test_knowledge_batch.py`, `tests/test_registration.py`。

**Interfaces:** Consumes `knowledge_batch.plan_batch(ready, context, limit=MAX_BATCH_CANDIDATES) -> dict`、`knowledge_domains.plan_registration(candidate, context) -> dict[str, bytes]`、`registration.plan(d, index, candidates, content, sources, targets, practices, checked)` の既存tuple戻り値、Task 2/3 scoped context/receipt。Produces 既存 `omission_reasons` と既存plan/registry file bytes。schema・write paths不変。診断コード追加は確定した定数のみ。

- [ ] **Step 1: RED/正負テストを作る。** Task 0で確認した実不具合を再現するテスト（名前 `test_registration_confirmed_<boundary>_regression` の `<boundary>` は確定した関数/理由に置換し、根拠を記録）。exact fixtureがなければsynthetic branchの検証と区別する。以下は独立した契約テストとして追加または既存のassertを拡張。
  - `test_valid_registration_single_and_dependency_pair_materialize`: 正規auth fixtureの単独SOURCE_REGISTERとSOURCE_REGISTER→MODEL_REGISTER、各々 `plan_batch` のitemsが全memberを含み、filesが既存許可pathに限定、file/record/expected-tree digestが正規計算と一致、canonical validation成功。依存pairはtopological順で親の成果を子が使える。
  - `test_registration_invalid_identity_quote_locator_url_lifecycle_fail_closed`: subTestで不正Quote、scope/target/model名、URL、hash/locator、ambiguous/negative/other-model lifecycle、duplicate scoped source、source ID conflictを拒否。旧ADOPT/LOWでも不正を採択しない。
  - `test_registration_missing_cycle_mixed_dependencies_do_not_apply_partial_group`: missing/cycle/mixed domain、親成功後に子失敗、他の独立有効groupを混在。失敗groupのfiles/working registry変化が残らず、独立groupは成功。依存を削除しない。
  - `test_materialization_reason_allowlist_never_leaks_untrusted_exception`: known internal reasonは許可コード、未知ValueError/TypeError/KeyErrorと外部文字列は `component_materialization_rejected`（または既存正規fallback）。raw例外/URL本文/Secret markerをsummaryに含めない。診断変更なしの場合は既存fallbackの契約を検証する。
- [ ] **Step 2: 実行・分類。** `python -m unittest discover -s tests -p 'test_knowledge_domains.py' -v`、`python -m unittest discover -s tests -p 'test_knowledge_batch.py' -v`、`python -m unittest discover -s tests -p 'test_registration.py' -v`。正当拒否をREDにしない。実候補4件のうち何件が再現可能か、各拒否境界を記録。過去のdependency不足（269731bfdb90…、9457cf947f49…、9ea7dd1fb107…）は既存回帰fixtureで検証、全実候補の採択は不要。
- [ ] **Step 3: 確認済みの最小修正。** `plan_registration` L1767–1815でcandidate-scoped Evidenceを使い、canonical working registryは成功groupのみから更新する契約を維持。Task 2/3で根因が解消した場合は二重修正しない。`_registration_target_excerpt` のexact binding、`registration.scope_request/plan` のliteral/identity/duplicateチェックは残す。入口の生成誤りなら該当の正規Identity生成のみ修正し、旧Candidateを書き換えない。再現により必要な診断だけ `registration_plan_rejected` 等の境界で固定内部reasonにmapし、`knowledge_batch.plan_batch` のallowlistに追加。任意のprefix/例外message passthrough禁止。既存generic fallback保持。実不具合が確認できなければ `NO_CONFIRMED_CODE_DEFECT` とし、検証緩和なし・有効fixture成立/正当拒否を記録。
- [ ] **Step 4: GREEN。** Step 2の3suite再実行。既存 `test_dependency_component_over_limit_is_never_split`, `test_validation_materializes_against_shared_context_not_candidate_binding`, `test_existing_scope_and_source_conflict`, lifecycle回帰を保持。失敗groupの部分適用と診断漏洩なし。変更が必要だった理由だけをdocsに反映。

**Deliverable:** AC-05/06/07。実Candidate固有の根因未確定は隠さない。Commitは明示承認時のみ（例 `fix: correct verified registration materialization defect`）。

## Task 5 — 統合受入、既存Publication・Control回帰、完了判断

**Files:** `tests/test_knowledge_pipeline.py`, `tests/test_knowledge_batch.py`, `tests/test_knowledge_cutover.py`（必要な追加テストのみ）、`docs/KNOWLEDGE_PIPELINE.md`。既存 `tests/fixtures/knowledge-publication/pr74-historical.json` は改変しない。製品コードの追加変更はTask 1〜4の確認済み範囲内のみ。

**Interfaces:** Consumes Tasks 1〜4の結果と既存 `run` / `_prepare_and_publish` / `knowledge_batch.prepare_batch` / `_FencedStore` / `_FencedEndpoint`。Produces AC-01〜09の証拠、残余リスク、許可された範囲の差分。AC-10は別承認・未実行。

- [ ] **Step 1: 統合テスト。** `KnowledgePipelineTests` に `test_recovery_prioritized_pipeline_reaches_semantic_batch_without_duplicate_effects` を追加（または既存full pipeline fixture拡張）。混在maintenance status下でsafe source再観測、正規saved registration Context→handoff→completed prior jobのReceipt認証→valid単独/依存component→既存prepare mock。非同期CI待ちを成功したmergeとみなさない。provider/attestation/State CAS/PR create各回数を照合し、再開時に重複なし。不正componentはHOLD、独立component進展。curate追加通常Fetch=0、未認証効果=0。assisted/autonomousの既存経路を各々維持。全HOLD解消は要求しない。
- [ ] **Step 2: 保全テスト。** `test_recovery_preserves_historical_published_batch_and_fences` を追加または既存テストでカバー。PR74固定fixtureをコピーしてcanonical bytes/digestをbefore/after照合、PUBLISHED/旧Merge/Evidence/intent不変、旧PR merge/dispatch回数0。stale master/epoch/policy/CAS競合・rate limit・quota unknown・untrusted provider拒否を既存suiteと新fixtureで確認。未解決active batchの停止を保持。
- [ ] **Step 3: 検証。** 下記を実行しexit status・件数を記録。既存CIの実際のコマンドも照合（変わっていれば現行の必要な既存検証を追加し理由記録）。

```bash
python compass.py validate
python compass.py render --check
python -m unittest discover -s tests -v
node --check web/app.js
node --check web/changelog.js
node --test tests/test_web.cjs tests/test_model_selection_web.cjs tests/test_changelog_web.cjs
git diff --check
git status --short
git diff --stat
```

- [ ] **Step 4: ドキュメントと差分確認。** `docs/KNOWLEDGE_PIPELINE.md` に実際に変更した観測/再開/診断の契約・上限・正当HOLDを記述。specの全件を再確認するが独立レビュー/訂正ループを自動開始しない。`git diff --name-only` と差分を対象範囲に照合。Workflow/Control/State/ledger/Provider/Pages/Health等の意図しない変更は除外。基準以外の既存変更を勝手に消さない。
- [ ] **Step 5: 承認された操作だけ実施。** ローカルCommitが許可されていれば明示パスをstageし、論理的に分離したCommitまたは一つのCommitを作成（例 `fix: unblock context recovery and semantic materialization`）。`git add -A` は使わない。Push/PR作成が明示承認されている場合のみfeature branchにpushして1 PRを作成、#68・#72への関連付け、AC表・未実行・根因分類を本文に記載。Issueの自動close指示は用いない（本番受入が別）。CI結果は対象HEADと結び付ける。CI未完了なら `COMPLETED_CI_PENDING` 等で報告し成功と断定しない。Merge、Release、production dispatchは別承認。
- [ ] **Step 6: Human Owner Checkpoint。** 実際の開始/最終HEAD、変更範囲、テスト結果、各AC、4件の分類と原本欠落、PR/CI状態、既存PUBLISHED保全、残余リスク、未承認操作を報告。`stop_here: true`, `next_task_started: false`。追加Findingのみを理由にレビュー/是正を自動起動しない。

## Acceptance traceability / 完了判定

| AC | Task | 合格証拠 |
|---|---|---|
| AC-01 | 1,5 | mixed 10 source fixtureでsafe fetch、上限・保護・active gate |
| AC-02 | 1,5 | 未認証cohortの再staging/effect 0、正規recovery維持 |
| AC-03 | 2,3,5 | 3 type再開、複数Run公平性、完全groupと容量 |
| AC-04 | 2,3,5 | exact receipt/settlement、追加推論/重複消費0、changed/pending/invalid拒否 |
| AC-05 | 0,4 | 4件の個別分類、原本欠落明示、確認済み根因の再現 |
| AC-06 | 4,5 | 正規auth単独/pairのplan・prepare mock・生成物/digest検証 |
| AC-07 | 4,5 | 不正evidence・identity・dependency拒否、部分効果/漏洩なし |
| AC-08 | 5 | PR74固定fixture保全、既存historical/canonical/publication回帰 |
| AC-09 | 1–5 | Control/CAS/Quota/CI/全予算・handoff identity回帰 |
| AC-10 | 本番別承認 | NOT_EXECUTED_BY_THIS_TASK。修正masterのsafe fetch/context再開/valid Semantic Batchを実測 |

AC-01〜09を満たせば実装Taskの完了判断が可能。AC-05は「4件すべて採択」ではなく、得られた証拠に基づく正直な分類と確認済み不具合の再現が要件。残存HOLD/正当拒否は記録し、無関係な有効経路を停止しない。未達ACは具体的な理由でPARTIAL/BLOCKEDを報告し、Owner判断で範囲内の成果を利用できるか決める。権限・データ保全の重大問題は該当Mutationをfail-closed。新規Finding数や全レビューPASSを無条件の完了要件にしない。

## Post-merge live acceptance (別承認・今回未実施)

既存#51の受入管理へ引き継ぐ場合に限り、OwnerがMergeと実測を承認した後に最新master/State/Controlおよびwriter実行状況を確認する。通常scheduleを優先し、手動Dispatch/Upstashは個別承認。safe通常Fetch、選択/繰越理由、Receipt認証、valid Semantic Batch PR生成、CI、canonical merge、公開manifest/Health、PUBLISHED settlementを区別して記録する。自然なSource変更により候補が正当にHOLDされることはあり得る。単なるWorkflow SUCCESSをAC-10成功としない。旧PR74 PUBLISHEDの保全、Quota/API使用、重複効果なしを確認。未到達なら未到達段階を記録してOwner判断で停止する。

## Plan checkpoint

```yaml
task: AGENT_COMPASS_CONTEXT_RECOVERY_AND_SEMANTIC_MATERIALIZATION
phase: WRITING_PLANS
selected_approach: B
design_approval: APPROVED_BY_HUMAN_OWNER
implementation_approval: PENDING
implementation: NOT_STARTED
commit: NOT_AUTHORIZED
push: NOT_AUTHORIZED
pr_creation: NOT_AUTHORIZED
merge: NOT_AUTHORIZED
production_acceptance: NOT_AUTHORIZED
checkpoint: HUMAN_OWNER_IMPLEMENTATION_DECISION
stop_here: true
next_task_started: false
```

本計画では6つのTaskに分けるが、独立セッション/個別PR/個別レビューの6回実施を意味しない。既存OpenCode等で一つの限定実装Taskとして順次実施することを推奨する。新たな設計レビューを必須としない。実装許可の有無と操作範囲をOwnerが判断するまで製品コードに触れない。
