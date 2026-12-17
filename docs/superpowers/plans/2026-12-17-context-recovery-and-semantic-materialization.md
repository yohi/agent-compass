# Context Recovery and Semantic Materialization Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Human Owner の実装承認がある場合に限る。レビューは必要性に応じ限定し、各Taskの独立レビューを自動的に要求しない。

**Goal:** Issue #68・#72の確認済み阻害を限定是正し、正当なSemantic Componentを既存Batch準備経路まで進める。全HOLD解消や特定の実Candidate強制採択は目的としない。

**Architecture:** B案。既存maintenance → curateの二段構成において観測と効果適用を分離する。既存CandidateのEvidence再構築と依存グループの公平な選択を共通予算内で行い、正規Receipt認証後に現行RegistryでMaterializationする。State schema、権限境界、Publicationは維持する。

**Tech Stack:** Python 3.12（既存CI）、unittest、既存GitHub Actions/REST adapter、Git、既存typed Candidate/Receipt/Batch contracts。新規依存なし。

**Spec:** `docs/superpowers/specs/2026-12-17-context-recovery-and-semantic-materialization-design.md`（Human Owner承認済みの原本、SHA-256 `ff94699b413c70e465674be86ad69cc168886f34d2bd886d45563fa70e8a3032`、27,153 bytes）。原本内の承認待ち表記は作成時点の記録。承認は後続チャットの明示承認による。原本を無断改変しない。

**Identity:** `AGENT_COMPASS_CONTEXT_RECOVERY_AND_SEMANTIC_MATERIALIZATION` / `yohi/agent-compass` / #68・#72 / #51全体受入。

**Plan status:** PLAN_DOCUMENT_REMEDIATED / HUMAN_OWNER_IMPLEMENTATION_APPROVAL_PENDING. 2026-12-17 Human Owner承認の限定文書是正 F-001〜F-004 を反映。正式Review Gate解除・実装承認を意味しない。以下のチェックボックス・コマンド・テスト契約は将来の実行指示であり、今回実行していない。

**Correction identity:** `AGENT_COMPASS_CONTEXT_RECOVERY_REVIEW_LIMITED_CORRECTION` / branch `feat/context-recovery-and-semantic-materialization` / reviewed HEAD `475377d35ba2995e0ac188a296ee6d7da9a506a5` / original plan SHA-256 `9147df9816ded8840fbd0bf46938b9f6848f613110bde26c7fa81ef054ef2022`. 本文書のみ改訂。承認済みspecのSHA-256・承認履歴は不変。Repository配置予定は従前の `docs/superpowers/plans/2026-12-17-context-recovery-and-semantic-materialization.md`（ローカル納品名の `-revised` は旧原本との区別のため）。Commit/Push/PRは今回未承認。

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
3. 優先再開の先頭groupがoversize/blocked、日付剰余の同期 — 固定集合・固定利用可能予算では全収容可能groupに有限周期の選択機会を与え、可変集合の成功は保証しない（Task 2）。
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

**Interfaces:** Consumes `run(mode, store, providers, endpoint, clock, *, stage=...)` の現行内部契約、`_select_resume_sources(due, extraction_pending, candidate_groups, eligible, blocked, today)` → `(selected, deferred)`、現行 `recover_maintenance_receipt_for_candidate` status。Produces run内の独立した観測skip集合・Maintenance保護集合・Extractor適格判定と既存summary。外部provider/State契約を追加しない。

**F-001 — 現行集合の全参照と責務（固定HEAD）:**

| `knowledge_pipeline.py` | 変更契約 |
|---|---|
| L2404–2412, 2417 | RECOVERABLE/READYとlinked BATCHEDのMaintenance候補の列挙。既存回復入力は維持し、観測skipとの兼用をやめる |
| L2439–2459 | statusの取得・正規化・既存all-STALE_MASTER/FAILED_STEP非BATCHED判定。正規化を報告だけでなく保護判定にも適用。混在では既存stale再発行許可を拡張しない |
| L2461–2464 | `_select_resume_sources` の `blocked` は安全な通常観測が不許可又は既存回復のみで充足され再観測不要と判定されたsourceだけ。Maintenance保護集合を渡さない |
| L2487–2491 | 通常Fetch skipは上記観測skip判定のみ。未確定Receiptの存在だけでskipしない |
| L2510–2527 | 検証済み完全snapshotと `extraction_fetches` の登録条件を維持。`candidate_context_resume` のみの取得は抽出候補にしない |
| L2528–2598 | 新しいMaintenance attestation/staging前の効果保護。既存候補ID/revisionチェックは維持し、新IDによる迂回も拒否 |
| L2711–2722 | Extractorの `ready_resume_source_ids` 除外を独立した観測/抽出適格条件へ変更。不確定Maintenanceの保護だけでは除外しない |
| L2791以降・active batch gate | 既存認証済みMaintenance回復、BATCHED専用処理、CAS/Controlは変更しない |

**判定契約（run内・永続化なし）:**
- `recovery_sources: set[str]` は既存回復列挙用。各回復結果は文字列かつ既存8 status（AUTHENTICATED/STALE_MASTER/FAILED_STEP/CONFLICT/PENDING_ATTESTATION/UNAUTHENTICATED/MISSING/UNAVAILABLE）に属する場合だけ採用。`None`、非dict、未知文字列、非文字列（unhashable含む）、例外を内部判定前に `UNAVAILABLE` へ正規化する。summaryにも同じ値を使う。`AUTHENTICATED` を観測成功や任意のstatusから推定しない。
- `observation_blocked_source_ids: set[str]` は現行source/host/authority・active gate等による観測不許可、又は認証済み回復のみで必要観測が充足し再取得不要なsource。正規AUTHENTICATED再利用を維持しつつ、独立して必要なSemantic/通常/Extractor観測が既存条件内で許される場合をMaintenance保護だけで排除しない。CONFLICT時も安全な読取が証明できなければ観測HOLD。混在STALE_MASTER+UNAVAILABLEはsource自体がeligibleなら観測候補。既存保護枠、完全group、1 source/Run、最大10、quota/Controlの条件は不変。
- `maintenance_protected_source_ids: set[str]` は未確定・競合・active BATCHED、既存の再発行許可条件を満たさない回復source。非BATCHEDの全件がSTALE_MASTER/FAILED_STEPの場合に限る現行 `stale_maintenance_ids` の再発行候補規則を保持する。混在時にstale subsetだけを再発行対象へ昇格させない。既存AUTHENTICATEDの正規効果回復はこの新規Mutation guardで禁止しない。新たな `maintainer` 呼出、Receipt発行、State staging/効果適用の前に既存source cohort/effectと照合する。Source ID、registry domainと対象source/evidence records、operationの書込効果、既存source/evidence digest・locator・prior decision pointer等の検証可能なidentityから非衝突を証明できない場合は当該sourceの新規Maintenance Mutationを全てHOLDする（今回の最小既定は保護source全体を保留する保守的方式）。観測日付、観測IDまたは新Candidate IDの相違、operation名の相違だけを非衝突根拠としない。SUPPRESS/REFRESH/RESTOREが同じsource cohortを更新し得ることを考慮。疑わしい効果は再発行/再適用0。無関係なSemanticは既存個別認証とpolicyのまま。
- Extractor適格は `stage != 'curate'`、quota既知、callable extractor、現行eligible source、観測skipではない完全な現在snapshot、既存 `extraction_fetches` 登録条件、state dict、`knowledge_state.extraction_snapshot_eligible(state, source_id, sha256)` の全てを満たす場合のみ。pending優先/通常の1 pick、無料Provider、既存予約/attempt制限を維持。Maintenance保護集合を抽出除外に流用しない。取得失敗/不完全/URLやhash不一致・既処理snapshot・context-only・quota_unknownは抽出しない。

- [ ] **Step 1: REDテストを書く。** 既存 `PipelineEndpoint`, `ReceiptPipelineEndpoint`, `CountingStore` と stale maintenanceテストのfixtureを再利用し、以下のテストを追加する。statusだけを捏造して認証済みに見せない。mockは判定境界に置き、許可済み効果と呼出回数を検証する。
  - `test_mixed_stale_unavailable_due_sources_allow_safe_observation`: 選択10 Sourceが各々STALE_MASTER+UNAVAILABLE混在。通常fetchが1件以上かつ10以下、同一sourceのfetch回数<=1、再構築可能な完全groupのbindingあり。maintainerによる不確定cohortへの新規attestation/再適用は0。
  - `test_observation_does_not_reissue_uncertain_maintenance_cohort`: UNAVAILABLE/MISSING/UNAUTHENTICATED/PENDING_ATTESTATION/CONFLICTおよびBATCHEDをsubTest。同一source/evidence recordsへの同じ又は競合効果を、異なるCandidate ID/観測日/観測ID・operationで生成。`assertEqual(new_maintenance_attestations, 0)`、`assertEqual(new_maintenance_staging, 0)`、`assertEqual(new_maintenance_effects, 0)`。旧identity不変、unrelated eligible Semantic観測は進む。CONFLICT時に安全なreadが許可されない場合はHOLD。
  - `test_unknown_maintenance_recovery_status_is_unavailable_before_effect_guard`: 回復例外、None、非dict、未知status、list/dict statusをsubTest。summary UNAVAILABLE、内部効果保護も同じ、STALE_MASTERとの混在で新規再発行0、安全なeligible通常Fetchと無関係Semanticの進行あり。
  - `test_mixed_maintenance_recovery_allows_eligible_extractor_but_no_effect_reissue`: 正規通常dueと完全現在snapshotを使い、`extraction_snapshot_eligible` がTrue、quota既知、extractor callableのとき `assertEqual(extractor_calls, 1)`、不確定Maintenance新規発行/効果0。pending extractionの正規優先も確認。
  - `test_extractor_recovery_preserves_existing_denials`: context-only、failed/incomplete/wrong URL/hash、ineligible、quota_unknown、extractor absent、snapshot eligibility Falseを個別fixtureで検証し `assertEqual(extractor_calls, 0)`、curate追加通常Fetch0。
  - `test_observation_preserves_protected_slots_and_fetch_dedup`: 同一sourceをroutine、pending extraction、複数groupが要求。10枠、nonurgent2（候補が存在する条件）、protective優先、既存抽出再開規則を検証。ineligible/redirect失敗は有効Context化せず、独立eligible groupは選択可能。
  - `test_authenticated_maintenance_reuse_and_active_batch_fence_preserved`: 正規AUTHENTICATEDは再取得不要ならskipし既存回復を維持。BATCHED/active gateに新観測を混入させない。旧STALE_MASTERのみの合法再観測テストを維持。
- [ ] **Step 2: RED確認。** `python -m unittest discover -s tests -p 'test_knowledge_pipeline.py' -v`。新しいmixed fixtureのfetch0等の既存不具合を確認。既に成立する安全性テストはbaseline PASSでも正常。fixture設定ミスでの失敗を根因扱いしない。
- [ ] **Step 3: 最小変更。** 上記F-001の全参照表・判定契約をそのまま `run` に実装する。特にL2711–2722のExtractor除外を旧集合から切り離す。保護判定をL2528–2598の新規maintainer呼出前に実施し、既存の正規回復は別経路に残す。`_select_resume_sources` のシグネチャ、`_recover_ready_maintenance`、既存active batch gate、認証・CAS/Fence、fetch/抽出予算は保持。
- [ ] **Step 4: GREENと回帰。** 上記unittestを再実行。`test_stale_maintenance_same_day_observation_reaches_maintainer`、`test_stale_maintenance_resume_does_not_suppress_pending_extraction`、`test_multi_source_recovery_round_trips_handoff_without_curate_fetch`、`test_ready_maintenance_resume_with_pending_extraction_does_not_evict_due_source` 等を維持。副作用の呼出回数、State差分、選択/skip理由を記録。

**Deliverable:** AC-01/02の再現と最小修正。Task 1だけで安全な通常Fetchが成立すること。Commitは明示承認時のみ（対象パス限定、例 `fix: separate source observation from maintenance effects`）。

## Task 2 — 既存Discovery Candidateの有界な優先回復 (#68-B)

**Files:** Modify `knowledge_github.py`, 必要最小限 `knowledge_pipeline.py`; Test `tests/test_knowledge_github.py`, `tests/test_knowledge_pipeline.py`, `tests/test_knowledge_curator.py`（回帰）。

**Interfaces:** Consumes 現行 `build_providers(endpoint, *, env=None)`、`snapshot['context']`、stateのcandidate/attempt、既存 `validate_candidate`, `revision_digest`, `_reobservation_digest`, `_staged_evidence_matches`、`_dependency_closed_discoveries`, `_persisted_dependency_closure_available`。内部adapterを `discover_candidates(snapshot, today, *, resume_candidates=()) -> list[dict]` とし、`resume_candidates` は `(priority_class: int, saved_candidate: dict)` のtuple列（0=CURATED/READYかつCONSUMED整合、1=VALIDATED/RECOVERABLEかつRESERVED整合、2=その他正規未完了）。旧2引数呼出は既存新規経路と互換。pipelineのprovider呼出・既存mockを同Taskで明示更新し、TypeErrorでfetchを再試行しない。戻り値は新規admission候補のtyped list（既存IDは重複追加しない）、既存候補の復元結果は同一 `context['candidate_contexts'][id]` への検証済みbindingとして返す。選択済みgroup ID順は必要時にTask 3へ渡すrun内情報のみ。State/Handoff schemaは不変。

**F-002 — 決定的な選択契約（spec §7.1の具体化）:**

1. 既存の `dependency_groups` / `_ordered_group` で実在依存とconflict closureを作り、groupのkeyを全member IDのsorted tupleとする。各groupを最優先memberのclass（0,1,2、新規のみ3）へ一度だけ割当。class内はkey昇順。固定集合から空classを除いた昇順のclass列を `classes`、長さを `C`、各classのgroup数を `n[c]` とする。blocked/oversizeもgroupとして残る場合はこの数に含め、選択時にskip。C=0は空結果。選択中に集合やclass番号を再計算しない。
2. `d = date.fromisoformat(today).toordinal()`（固定UTC日付）、`phase = d % C`、`round = d // C`。class列をphaseから循環順に走査し、各class内group列を `round % n[c]` から循環順に走査する。class内とclass間の剰余に同じdを直接使わない。最初のclassの最初のgroupを優先試行し、全class・全groupを各々最大1回走査。既存active batch専用経路・通常Source保護枠は先に適用する。選択済みgroupの順序をそのまま容量処理へ渡す必要があればTask 3で扱う（条件付き修正を維持）。
3. 固定eligible集合・固定利用可能予算（既存保護・必須処理後の残枠、group単独の必要候補数/linked page/byte/mandatory bindingが収まる条件）では、class cの各groupが先頭試行となるのは最大 `C * n[c]` UTC日以内、全groupの先頭試行の上界は `C * max(n[c])` 日、順序全体の繰返し周期は `C * lcm(n[c] for c in classes)` 日。これは連続UTC日付ごとに実行機会があり、同じ入力・予算の仮定での選択機会。例 C=2, n=[2,2] なら4日で先頭が4groupに一巡する。同一日・同一入力では同じ順序で、同日複数Runによる公平性の追加進展は保証しない。
4. groupごとに未使用候補数・未取得canonical URL・linked page/byteとmandatory Evidenceの必要量を共有予算に対し試算。blocked/oversize/欠損/不正なら理由付きdeferし次groupを探索。group全体の検証・容量確保前に有効bindingやadmissionを公開しない。実際に行ったfetch試行と取得byteは失敗/不採択でも予算計上、同一Runのcanonical URL取得結果・失敗は共有し重複取得なし。取得byte上限超過時は結果を使用しない、既存の制限/早期打切りを維持。既に取得したsnapshotを別groupで使う場合も各candidate固有bindingは厳密に検証する。先頭試行=取得成功/採択成功ではない。可変集合、欠落実行日、外部Evidence変化、API/取得失敗、上限を跨ぐgroupに無条件の有限成功を約束しない。
5. 容量上限は既存 `MAX_BATCH_CANDIDATES`、linked page 10、32 MiB、抜粋予算、Handoff 100/32 MiB。新規classにも周期内で先頭機会を与え、残り枠でも新規groupを試す。新規予約専用の追加枠は作らない。新しい永続cursor、Work Queue、State schemaを導入しない。

**F-003 — 観測とadmissionの境界（spec §7.2の具体化）:**

- `discovery.py:extract` L93–116と `knowledge_github.py` L599–677：現行正規indexを同一Runで1回fetchし、exact final URL・完全正規化snapshotを検証。`discovery.extract(raw, fmt, index['url'], index, set())` で全許可済み現行観測pairsを取得する（既存 `candidate_url`/model prefix等の検証は維持）。新規用pairsは従来の `known_urls` membership判定と同じ方法でlinkのみ除外し、従来どおり `knowledge_domains.discover_candidates` に渡す。登録済みURLが新規フィルターで落ちても全観測mapに存在すれば `observed`、正規取得成功かつ全mapに存在しなければ `not_observed`、取得失敗なら `observation_unavailable`。後二者を混同しない。保存済み復元では全観測mapから exact `discovery.identity(kind,value)` とpairを検証、new bindingでは新規用mapと従来の生成規則を維持。どちらも同じ観測snapshot/cache/予算を用いる。
- 保存済みproposedは検証すべきclaimであって取得権限ではない。current index定義・pair、`registration.scope_request` 相当の現行target scope/identity、URLがindexそのもの又は現行indexに存在する許可済みexact linkであること、`candidate_url`/同一host/redirect/size規則を取得前に確認する。index/identity消失・fetch不成功時に旧Receiptやproposedだけからlinked URLへfetchしない。Registry既登録sourceのID/URL/target競合、未登録discovered IDは現行index/target URLに結び付いたEvidenceのみを許容。その他source IDsも現行の正規source/index/verified bindingに一意に解決できるものだけ。曖昧/欠落はHOLD。
- `knowledge_github.py` L720–869の新規用Evidence追加・DISCOVERED→VALIDATED組立は保存済み候補へ流用しない。saved candidateをdeepcopyで読取るだけとし、保存済みEvidence配列（順序も）、candidate ID、revision、proposed、dependencies、provenance、attempt/receiptを変更しない。current snapshotsで全source IDs、final URL、complete、全文SHA-256、unicode-codepoint locator、excerpt SHA、exact target source/registration snapshotを再構築し、現行 `source_context` を同じ順序で形成。登録系でtarget source IDのsnapshotとtarget URLのregistration snapshotは同一内容/sha/URL。current context/registryを使い、古いscopeを注入しない。
- `_staged_evidence_matches` L1508–1558の現行契約：bindingの `candidate_revision_digest == revision_digest(saved)` 又は `candidate_reobservation_digest == _reobservation_digest(saved)` が必要。後者は `provenance.checked_at` だけを固定値 `2000-01-01T00:00:00Z` に正規化してrevision digestを算出する既存関数を用いる。保存行を書き換えず、観測時刻だけ異なる正規再観測の互換性を許容し、それ以外のimmutable content差を無視しない。`verified_evidence == saved['evidence']`、非空、`evidence_digest == sha256(canonical(saved['evidence']))`、現行context_digest/policy/master/workflow/epoch、全snapshot/locator/excerptの一致はAND条件。登録固有のtarget source/observed identity検証もAND。Evidence変更時は旧bindingを出さない。正規historical accounting/revalidationのみ、別candidateは正規生成し旧IDを置換しない。
- State上のclosureと同一RunのContext closureを分離：`_dependency_closed_discoveries` L1900–1958は新規候補のみadmitし、既存rowを上書きしない。`_persisted_dependency_closure_available` L1961–1992は全transitive parentの実在・正規型・同一ID・eligible状態（DISCOVERED/EXTRACTED/VALIDATED/RECOVERABLE/CURATED/READY）を検証する。欠落/cycle/terminal/不整合はdefer。BATCHED専用経路は一般resumeに混ぜない。新規生成の `admitted_candidate_ids` をsaved Context復元のState admission条件として使わない。選択group内の必要なsaved/new依存をtopological順で検証し、同一Runで必要な全memberの正規bindingを用意してからgroupをpublishする。Stateに既存親が存在するだけでは同一Runのbindingやauthを満たしたとみなさない。新規子のState書込みは親が先に永続化されていることを既存CASで再確認。既存親を新規staging/推論へ回さない。既存親が既に正規canonical化されている場合も依存IDを消したり無条件に代替せず、現行の正規dependency/Registry契約が明示的に成立する場合のみ進める。現行registration `_ordered_group` が必要な親を要求する場合は親のない子をHOLD。
- `knowledge_pipeline.run` L2840–2869では新規listを既存admissionへ渡し、savedの正規bindingを既存 `work` の同じIDに結合する。重複・不一致bindingはHOLDし、古い/stale mapでshadowしない。L2871以降の既存State CAS、Handoff検証、curateの `_staged_evidence_matches` / `_candidate_result` / receipt authority、`plan_registration` と `registration.plan` の現行working registry/duplicate/scope/literal検証を保持。known URLであることは採択資格ではない。重複登録や不正ID/Evidenceを許容しない。

- [ ] **Step 1: REDテストを書く。** `GitHubPipelineEndpointTests` の `test_discovery_provider_supplies_verified_excerpt_to_curator_context` 等のfixtureを拡張する。
  - `test_discovery_resumes_saved_registration_types_before_new_work`: 3 registration typesの既存VALIDATED/RECOVERABLE+RESERVEDとCURATED/READY+CONSUMEDを混在。現行index/target/evidence完全一致時に優先再開し、同じID・Evidence・revisionを保持、terminal/MERGEDと専用BATCHEDは一般選択に入らない。
  - `test_registration_resume_shares_discovery_budget_and_rotates_groups`: F-002の固定集合条件で `C=2,n=[2,2]`、1 group分の残枠、連続4 UTC日で `assertEqual(set(first_selected_groups), set(all_four_groups))`。開始日phaseを変えても4日以内。同一日/同一入力・順序違いで同一出力。追加subTest `C=3,n=[2,3,4]`、異なるgroupサイズ（各々単独収容可）、12連続日以内に全groupが先頭試行/選択機会あり、36日（3 × lcm(2,3,4)）で順序周期再現。高優先が常に残る条件でも下位・新規に機会。
  - `test_registration_resume_skips_blocked_oversize_groups_with_shared_caps`: blocked/oversize/取得失敗group混在、独立収容可能groupは先頭機会で試行、部分group有効化0、同日決定性、候補数<=MAX_BATCH_CANDIDATES、linked fetch<=10、採用linked bytes<=32*1024*1024、超過応答未使用、実試行/byte計上、mandatory Evidence完全、同一URL試行<=1。Handoff上限・optional規則はTask 3。
  - `test_registration_resume_rejects_changed_evidence_and_untrusted_url`: index消失、observed identity消失、URL/redirect不許可、source hash/locator mismatch、scope changeで旧bindingなし、任意URLへのfetchなし、旧State/receipt保持。新しい証拠は別の正規Candidate生成のみ。
  - `test_saved_registration_observation_distinguishes_known_removed_unavailable`: current index内known URLは新規発見listに0、saved再観測mapではidentity一致。消失URL/取得失敗は別理由、旧proposedのみのlinked fetch=0。current index fetch=1、saved/new共有linked cache。Registry重複があれば正規Materialization拒否。
  - `test_saved_registration_reobservation_preserves_exact_revision_and_evidence`: 全Evidence一致、checked_atだけ異なる正規観測で `_staged_evidence_matches` True、旧row bytes/ID/revision/Evidence/dependencies/reservation/receipt不変。digest/locator/immutable field/identity変更でbinding無し。new-only追加Evidence処理のsaved適用0。
  - `test_saved_registration_requires_state_and_same_run_dependency_closure`: 正規State親あり・完全Contextで親子復元、親の新規admission/staging 0。State親欠落/非eligible/cycle、親Context欠落、親が別groupでbudget外、既存親が新規discovery filter対象外のケース。親なし子のadoption=0、独立groupは進む。duplicate scoped sourceはauth済みでも拒否。saved/newのcandidate/page/byte/Context共通予算と同一Run重複0。
  - `test_registration_resume_authenticates_existing_receipt_without_new_inference`: 現行AUTHENTICATED Receiptのmaintenance→curate fixture、RESERVED→CONSUMEDは1回、provider追加呼出0、再試行/CONSUMED再開で重複消費0。quota_unknown時のreceipt-only既存規則も維持。
  - `test_registration_historical_accounting_is_not_duplicate_inference`: F-004のA/B/C（下記）を分離。Bの歴史精算Runはprovider呼出0・旧Verdict適用0・既存予約consume1。次の許可されたRunでは既存ルールが許す新規予約/推論のみ（正常fixtureで1回、quota/attempt/authority拒否fixtureで0）。Cは強制consume/replay/refund/reset/再予約0。
- [ ] **Step 2: RED確認。** `python -m unittest discover -s tests -p 'test_knowledge_github.py' -v` と `python -m unittest discover -s tests -p 'test_knowledge_pipeline.py' -v`。saved候補が通常resume groupから除外され新規選択に依存する問題を再現。既存テストが示す設計上の意図的HOLDを失敗扱いしない。
- [ ] **Step 3: Saved候補を選ぶ。** `knowledge_pipeline.run` の既存State読取結果から、F-003のState closureを満たすregistration typesかつ正規resume可能な状態の候補を集める。既存attempt rowに基づくclassとimmutable saved rowを上記adapter引数へ渡す。候補の優先性は認証の代替ではない。新規候補と共有するgroup選択入力を構築し、active BATCHEDは専用経路に残す。
- [ ] **Step 4: 観測と公平性。** `knowledge_github.build_providers` 内でF-003の全観測mapと新規発見用mapを作成し、F-002のmixed-radix選択を実装する。`_select_dependency_closed_candidates` の既存2引数契約を保持しつつ、group順序を内部で明示する（必要な拡張は内部のみ）。`d % C` と `(d // C) % n[c]` を使用し、単独収容可能な固定groupの有限周期テストを満たす。blocked/oversize/不完全groupはskip、共通予算・cache・既存上限を維持する。
- [ ] **Step 5: Exact bindingを形成。** F-003の取得許可・exact binding・State closure・同一Run Context closureの全条件を適用する。saved復元は既存IDのbinding更新のみ、新規listは既存State admissionに限定。失敗groupの仮bindingを公開しない。L2840–2869の結合順と重複拒否、既存Handoff/Curator/Materialization境界を保つ。F-004のReceipt区分を守り、認証を擬似生成しない。
- [ ] **Step 6: GREEN。** Step 2の2suiteと `python -m unittest discover -s tests -p 'test_knowledge_curator.py' -v`。既存 `test_candidate_cap_selects_dependency_closed_components_and_keeps_unrelated_work`、`test_discovery_persists_only_dependency_closed_candidates_and_resumes_with_parent`、`test_attested_resume_zero_calls`、historical settlementテストを維持。正規新規推論は既存Quota内のみ。

**F-004 — Receipt回復と歴史精算の受入区分（Task 2・5共通）:** `knowledge_curator.py` L815–839の正規処理を維持する。以下の名称は計画の分類であり新規runtime statusの追加ではない。

| ケース | 許可する効果と検証条件 |
|---|---|
| A. 現行AUTHENTICATED | 現行Context/authorityで正規回復。既存reservationがRESERVEDなら1回のみCONSUMED、既にCONSUMEDなら再消費0、同じReceiptの追加推論0。既存の正規ADOPT判定とMaterializationを別に検証 |
| B. STALE_AUTHENTICATED | 現行のhistorical accounting条件のみ：未解決予約1件かつRESERVED、pending_operation/next_purposeなし、VALIDATED/RECOVERABLE等、既存関数の全条件を満たした場合のみ精算。旧Verdict/revision/evidence request適用0、当該精算Runの追加推論0。既存 `historical_receipt_settled` / `historical_receipt_owner_required` を区別。ADOPT/NEED_EVIDENCEかつLOW/MODERATE等の既存safe_to_recurate条件でのみ、後続の許可済み通常Runに正規再評価可能。新規予約は現行authority・Quota・attempt/technical recovery制限内。歴史精算に伴う正規新規推論まで禁止しない。その他はOwner判断。古いReceiptを新しいContextの採択証明としない |
| C. UNAVAILABLE / INVALID / CONFLICT | 未認証・不正・競合Receiptは既存HOLD/Owner判断。既存正規reconciliationを迂回しない。強制consume/recovery、無断再予約、replay/refund/reset、旧Verdict適用は禁止。無関係な正規新規候補の処理は既存条件内で別に評価 |

**Deliverable:** AC-03/04の回復・公平性・認証。固定証拠の再取得不能は理由付きHOLDでよい。Aの追加推論0とBの後続正規再評価を混同しない。Commitは明示承認時のみ（例 `fix: prioritize evidence-bound discovery recovery`）。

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

- [ ] **Step 1: 統合テスト。** `KnowledgePipelineTests` に `test_recovery_prioritized_pipeline_reaches_semantic_batch_without_duplicate_effects` を追加（または既存full pipeline fixture拡張）。混在maintenance status下でsafe source再観測、正規saved registration Context→handoff→completed prior jobのReceipt認証→valid単独/依存component→既存prepare mock。非同期CI待ちを成功したmergeとみなさない。provider/attestation/State CAS/PR create各回数を照合し、再開時に重複なし。Task 2 F-004のA/B/Cを別fixtureで検証：Aの追加推論0・重複消費0、Bの歴史精算時の旧Verdict適用0・追加推論0・正規精算1回と後続許可Runの正規予約（quota/attempt/authority範囲内）、Cの強制回復/無断再予約/refund/reset 0。Bで許される正規新規推論をAの重複として失敗扱いしない。不正componentはHOLD、独立component進展。curate追加通常Fetch=0、未認証効果=0。assisted/autonomousの既存経路を各々維持。全HOLD解消は要求しない。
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
| AC-01 | 1,5 | F-001 mixed 10 source fixtureでsafe fetch、独立Extractor適格、上限・保護・active gate |
| AC-02 | 1,5 | F-001 未知/例外statusのUNAVAILABLE正規化、別ID/日付でも未確定cohort再staging/effect 0、正規recovery維持 |
| AC-03 | 2,3,5 | 3 type再開、F-002有限周期（2×2等）、F-003全観測map/State・Context closure、完全groupと容量 |
| AC-04 | 2,3,5 | F-003 exact Evidence/revision、F-004 A: 現行回復の追加推論/重複消費0、B: 歴史精算のみ・旧Verdict適用0・許可後続再評価、C: HOLD/Owner判断。changed/pending/invalidの既存契約 |
| AC-05 | 0,4 | 4件の個別分類、原本欠落明示、確認済み根因の再現 |
| AC-06 | 4,5 | 正規auth単独/pairのplan・prepare mock・生成物/digest検証 |
| AC-07 | 4,5 | 不正evidence・identity・dependency拒否、部分効果/漏洩なし |
| AC-08 | 5 | PR74固定fixture保全、既存historical/canonical/publication回帰 |
| AC-09 | 1–5 | F-001 Extractor既存拒否、F-002/003共有予算、Control/CAS/Quota/CI/全予算・handoff identity回帰 |
| AC-10 | 本番別承認 | NOT_EXECUTED_BY_THIS_TASK。修正masterのsafe fetch/context再開/valid Semantic Batchを実測 |

AC-01〜09を満たせば実装Taskの完了判断が可能。AC-05は「4件すべて採択」ではなく、得られた証拠に基づく正直な分類と確認済み不具合の再現が要件。残存HOLD/正当拒否は記録し、無関係な有効経路を停止しない。未達ACは具体的な理由でPARTIAL/BLOCKEDを報告し、Owner判断で範囲内の成果を利用できるか決める。権限・データ保全の重大問題は該当Mutationをfail-closed。新規Finding数や全レビューPASSを無条件の完了要件にしない。

## Post-merge live acceptance (別承認・今回未実施)

既存#51の受入管理へ引き継ぐ場合に限り、OwnerがMergeと実測を承認した後に最新master/State/Controlおよびwriter実行状況を確認する。通常scheduleを優先し、手動Dispatch/Upstashは個別承認。safe通常Fetch、選択/繰越理由、Receipt認証、valid Semantic Batch PR生成、CI、canonical merge、公開manifest/Health、PUBLISHED settlementを区別して記録する。自然なSource変更により候補が正当にHOLDされることはあり得る。単なるWorkflow SUCCESSをAC-10成功としない。旧PR74 PUBLISHEDの保全、Quota/API使用、重複効果なしを確認。未到達なら未到達段階を記録してOwner判断で停止する。

## Limited document remediation record (2026-12-17)

| Finding | 是正箇所 | 未実証事項 |
|---|---|---|
| F-001 | Task 1 Interfaces/全参照表/判定契約、Step 1/3、AC-01/02/09 | 製品変更後のRED/GREEN、実Source Fetch/Extractor成立 |
| F-002 | Task 2 Interfaces/有限周期契約、Step 1/4、AC-03 | 実装の公平性、変動集合/外部取得による結果 |
| F-003 | Task 2 Interfaces/観測・admission契約、Step 1/3–5、AC-03/04 | 保存済み実候補の再観測、当時のEvidence/Handoff取得可否 |
| F-004 | Task 2 Receipt区分/Step 1、Task 5 Step 1、AC-04 | 実装時の現行認証・歴史精算・後続再評価の回帰結果 |

設計原本、B案、Task 0〜5、AC-01〜10、HOLD/authorityは不変。本是正は文書のみ。正式Gate解除・実装開始はHuman Owner判断。独立再レビューを自動起動しない。

## Plan checkpoint

```yaml
task: AGENT_COMPASS_CONTEXT_RECOVERY_AND_SEMANTIC_MATERIALIZATION
phase: DOCUMENT_REMEDIATION
reviewed_head: 475377d35ba2995e0ac188a296ee6d7da9a506a5
document_remediation: F001_F004_APPLIED
formal_review_gate: NOT_AUTOMATICALLY_CLEARED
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
