# Agent Compass — Context Recovery and Semantic Materialization 限定統合是正設計

| 項目 | 内容 |
|---|---|
| Design ID | AGENT_COMPASS_CONTEXT_RECOVERY_AND_SEMANTIC_MATERIALIZATION |
| Date | 2026-12-17 JST |
| Repository | `yohi/agent-compass` |
| Related Issues | #68, #72（統括 #51） |
| 採択方式 | B — Recovery優先型の限定統合修正 |
| Status | DESIGN_PROPOSED / HUMAN_OWNER_DESIGN_APPROVAL_PENDING |
| 基準master | `665bd8c16aceb9ab5771d44d0c168c693c83d4fe` |
| 観測State | `5a232a662132266e208d132754d734f9fdbe3c9a`（12/17実測時点。実装開始時に再取得） |
| 想定配置 | `docs/superpowers/specs/2026-12-17-context-recovery-and-semantic-materialization-design.md` |

本書は設計案であり、実装・Commit・Push・本番実行・Issue更新を承認するものではない。B案はHuman Owner採択済みだが、本書の詳細設計は承認待ちとする。

## 1. Intent / Goals / Non-goals

本来の目的は、公式Evidenceに基づくSemantic Knowledgeの継続的な採択・公開である。新規候補数、LLM呼出数、Workflow SUCCESS、HOLD削減は単独の成功条件としない。

- G1: Maintenance Receiptの不確実性が無関係なSource観測とContext再構築を飢餓状態にしない。
- G2: 既存RESERVED・CURATED・READY Candidateに有界かつ公平な再開機会を与える。再開不能は具体的な理由で保留する。
- G3: 認証済みかつ現行Evidence・Registry・Dependencyに適合するSemantic Componentが既存Batch計画・準備経路へ到達する。
- G4: 正当な拒否、証拠不足、未実行、実装不備を区別し、誤採択・重複効果・永続State破損を防止する。

非目標: 全HOLD解消、全既存Candidate採択、全Sourceの強制再取得、汎用Work Queue新設、State schema移行、#42一般stale batch回復、#64 Upstash/Quota変更、#69 Source Lifecycle、#71 Sonar全体、#66 Local Evaluation、#70 Legacy移行、#52 Advisory有効化、Publication方式変更。LLM判定は採択権限ではない。登録対象名やURLを推測で補完しない。

## 2. Evidence baseline

### 2.1 本番実測（公称時刻ではなくRunログと固定Stateを根拠にする）

| JST | Run ID | 通常Fetch | Maintenance context holds | Curator context holds | 新規attestation | 認証済みReceipt報告 | 最終結果 |
|---|---|---:|---:|---:|---:|---:|---:|
| 12/14 | 49242831438 | 0 | 46 | 105 | 1 | 0 | NO_ELIGIBLE_CANDIDATES |
| 12/15 | 49563093663 | 0 | 46 | 106 | 12 | 0 | NO_ELIGIBLE_CANDIDATES |
| 12/16 | 49757243676 | 0 | 46 | 114 | 6 | 4 | NO_ELIGIBLE_COMPONENTS |
| 12/17 | 49943143562 | 0 | 46 | 122 | 11 | 2 | NO_ELIGIBLE_COMPONENTS |

各Runで通常Source選択10、Maintenance回復12 sources / 35 statuses（STALE_MASTER 25、UNAVAILABLE 10）、Extractor NOT_SELECTED / no_eligible_verified_source。通常FetchはDiscovery index/linked pageの内部取得と区別する。12/16の4件と12/17の2件は重複を含み、累積6件の認証成功を意味しない。12/17の2件は12/16の4件の部分集合。Stateは12/15確認時から99 commits進み、新規CandidateとAttempt各29件、Batch追加なし。Curator保存月次77→106、12/17 UTC日次11/30・月次106/300、reconciliation=false、drain={}。API試行2605/3657/3451/3812、失敗・延期0。Provider実課金は独立未検証。

PR #74のBatch `934e4aeb03970d2394b1498432b62e4025b2f4cb5c6baa8859eae1c2677db75a` はPUBLISHED、旧Merge `e69d8e1d057c206d9e5087df8896af879cf60728` とHistorical Publication Evidenceを保持。Control epoch4/pipeline/autonomous。Publication復旧済みを前提とし、完全自律Semantic E2E成功は未観測。

### 2.2 固定CandidateとReceipt

| ID（全長） | Source / Type | State / Attempt | Receipt / 拒否 |
|---|---|---|---|
| `0289f73e293b772d42a77c4113bd1fc163d446613a6474c967fbb5e1f052711a` | moonshot-index / SOURCE_REGISTER | RECOVERABLE / RESERVED | 7674816359、candidate_context_unavailable |
| `08c5298bb09d1153ee785b9adfb9de2ec2bbf65561fe0224391845096b521309` | openai-guides / MODEL_REGISTER | RECOVERABLE / RESERVED | 7692556409、12/17 candidate_context_unavailable |
| `0215fdb8bc3df7c352c314bd8d7f3e4df0882b359baf8002225f0fab4dfd5633` | openai-developer-blog / SOURCE_REGISTER | CURATED / CONSUMED | 7738884391、単独component拒否 |
| `036031c7fcb417cd3c3255c4cd2ca360f440888b96f28eb79a63411626233b2a` | openai-guides / SOURCE_REGISTER | CURATED / CONSUMED | 7738905014、単独component拒否 |
| `047be5984da385ed24b5305cd9117494a89c9e22d09e5b097b9ba879023530d8` | google-models / SOURCE_REGISTER | CURATED / CONSUMED | 7738924757、依存component拒否 |
| `c09a80bc04c85b6763f569e14a56e1545855f9b1c176e2610a3ec585d3acca48` | google-models / MODEL_REGISTER | CURATED / CONSUMED | 7739087545、直前行に依存 |

全6件の観測VerdictはADOPT/LOW。上4件ではなく後半4件が認証済みCURATED。12/16は3 components（単独2、依存ペア1）がcomponent_materialization_rejected、12/17は単独2 componentsで同理由。過去の#72対象（269731bfdb90…のmaterialization拒否、9457cf947f49…/9ea7dd1fb107…のdependency不足等）も既存回帰対象だが、全件の再現・採択を必須にしない。

### 2.3 確認済みコード経路と未確定事項

- `knowledge_pipeline.py:2413–2459, 2487–2491`: 全saved Maintenance Candidateが非BATCHEDかつ全statusがSTALE_MASTER/FAILED_STEPのときのみSourceをready_resume_source_idsから外す。UNAVAILABLE混在により今回のdue10すべてがFetch前にskipされる経路を確認。個別UNAVAILABLE原因は未確定。
- 同 `1995–2047, 2250–2268, 2654–2695`: 完全Evidence source groupの選択と再観測は存在するが、blocked sourceにより選択不能。登録系3 typeは通常resume groupから除外され、Discoveryに依存。
- `knowledge_github.py:589–869`: Discoveryのdependency-closed選択、linked page上限、Evidence検証を確認。過去のRESERVED/CURATEDを優先する保証は確認できない。個々の再選択不能理由は未確定。
- `knowledge_pipeline.py:2964–2975` はCandidate固有Context欠落時にCurator呼出前にHOLD。`knowledge_curator.py:694–850` の認証・historical settlementを直接迂回しない。
- `knowledge_batch.py:218–226, 1229–1300`、`knowledge_domains.py:1661–1835`、`registration.py:59–130`: Registration component計画・正規Evidence・重複・Scope・Identity検証を確認。多数の例外がregistration_plan_rejected、component_materialization_rejectedへ集約される。具体的な4件の失敗箇所は未確定で、検証が正当な可能性もある。
- `knowledge_github.py:228–275, 478–546, 4745–4831`: Handoffは既にEvidence snapshotとregistration URLを限定保持し、同一Run/attempt/master/workflow/epoch/context/policyに拘束。今回のログにはhandoff capacity失敗を示す根拠がない。Handoff全体の再設計を前提にしない。

## 3. Approaches / 採択理由

| 方式 | 内容 | Trade-off |
|---|---|---|
| A | #68、#72を順次個別修正 | 分離容易だがmaster更新と実運用確認が複数回になり、Receipt互換性への影響が増える |
| B（採択） | 既存Pipeline内で観測・回復・Materializationの境界を限定是正 | 論理変更は分離してテストし、原則1 PR。既存State/Publicationを再利用できる |
| C | Durable Work Queueへ全面再設計 | 長期回復能力は期待できるがschema移行・運用増大。本件に必要との証拠なし |

BはHuman Owner採択済み。以下の優先クラス、予算配分、診断方針、停止条件は本書で具体化した設計提案であり、まだ承認されていない。実装時は原因を確認し、必要な差分だけ残す。

## 4. 保持する安全性契約

1. Control/live master/workflow/epochと既存authority検証、CAS、single-writer concurrency、Trusted CI、canonical merge、Publication settlementを変更しない。Stateは既存正規APIのみ。疑義のある変更操作はfail-closed。
2. Receiptは既存の正規認証を通す。ADOPT文字列、bot commentの存在、同一runの未完了stepだけでは効果を認めない。異なるmasterのReceiptは既存互換性検証・歴史精算規則のみで扱う。epoch/policy/context不一致を黙認しない。
3. Candidate ID、revision、Evidence locator/digest、reservation ID、receipt SHA、依存先を上書き・再利用・捏造しない。既存RESERVEDを再推論するために消去しない。CONSUMEDの重複消費・refund・reset禁止。
4. SOURCE_FETCHは既存official source/許可Host・canonical URL・redirect・サイズ制約内。外部データはuntrusted。Source本文や生例外、Secretをログ・永続Stateに追加しない。
5. 無料Provider限定・paid fallback禁止・Curator日次30/月次300（現行runtime値）・Extractor既存上限を維持。新規利用枠を追加しない。quota_unknownは現行の推論/Mutation停止規則に従う。
6. PR #74のPUBLISHEDと証拠を保持。古いBatch再Dispatch・再Mergeなし。未解決Batchの既存停止契約が優先。

## 5. 提案アーキテクチャ

```mermaid
flowchart TD
    S[既存Stateと現行Registry] --> G[既存Control・Batch回復Gate]
    G --> O[有界Source/Discovery観測]
    G --> R[既存Receipt回復判定]
    O --> C[Candidate固有Context再構築]
    R --> C
    C --> H[同一Run限定Handoff]
    H --> A[既存Curator認証・精算]
    A --> D[Dependency-closed Materialization]
    D -->|正当なcomponent| B[既存Batch計画・準備・CI・公開]
    D -->|証拠不足または拒否| F[有界理由コード・HOLD]
```

観測と権限を分離するが、既存Pipelineの二段構成（maintenance → curate）を変更しない。curateによる追加通常Fetchは導入しない。新しい永続queueや第三のstageは不要。

## 6. #68-A: Source観測とMaintenance効果の分離

### 6.1 選択契約

現行ready_resume_source_idsの一つの集合に観測skipとMaintenance効果保護の異なる責務を持たせない。実装内部で少なくとも「再観測が必要か」「既存効果を回復・適用できるか」を別々に判定する。名称は実装裁量。

| 状況 | Source観測 | Maintenance効果 |
|---|---|---|
| AUTHENTICATED・正規replay可能 | 再利用で十分ならskip、他のSemantic/routine需要があれば有界に観測 | 現行の認証・重複防止の範囲のみ |
| STALE_MASTER/FAILED_STEP | 既存の再観測許可条件を保持 | 現行正規経路以外の旧効果適用禁止 |
| UNAVAILABLE/MISSING/UNAUTHENTICATED/PENDING_ATTESTATION | 許可されたSourceなら読み取り観測候補にできる | 不確かなReceiptの適用・再発行を禁止 |
| CONFLICT | Source読取自体が安全な場合だけ観測 | 当該競合効果の適用・再発行禁止、既存Owner境界 |
| BATCHEDまたはactive batch | 既存reconciliation gateが許可する範囲の無関係な観測のみ。既存Batchに対する観測結果の混入禁止 | 再処理・identity変更禁止 |
| Source自体がineligible / redirect不許可等 | 禁止 | 禁止 |

読取観測は既存typed observationからContextを作るためだけに利用可能。未解決Maintenanceの効果を再生成・再適用する抜け道にしてはならない。同一cohort/effectの衝突や重複が排除できない場合は、新たなMaintenance Candidate/ReceiptのstagingもHOLD。無関係なSemantic Context回復・Extractorについては既存の権限と予算を満たすときのみ進める。

### 6.2 予算・公平性

既存通常revalidation最大10 slots、nonurgent保護枠2、既存protective優先・抽出再開規則を維持。1 Sourceにつき通常Fetchは同一Runで最大1回。完全Evidence groupが収まらなければ部分的に選択して有効扱いせず、理由を残して繰越す。すべてのeligible groupが各Runで必ず選ばれるとは保証しないが、同じblocked/oversize groupが他の選択可能groupを永続的に遮断しない。

## 7. #68-B: Discovery Candidateの優先再開

### 7.1 対象と優先順

現行Stateから登録系 `SOURCE_REGISTER`, `MODEL_REGISTER`, `MODEL_LIFECYCLE_UPDATE` の再開対象を選ぶ。正規に処理可能なCURATED/READY（消費済みReceiptあり）、RESERVEDを持つVALIDATED/RECOVERABLE、その他未完了候補、新規Discoveryの順を基本とする。既存active BATCHEDは専用回復経路だけ。MERGED/terminalは新規採択対象にしない。対象は既存state/attempt整合と現行controlを検証したものだけ。

同じ優先クラスではstable ID順を日付UTCによる循環開始位置で回す等、固定集合で順番が回る決定的な方式とする。単なる辞書順固定で繰越を独占しない。高優先クラスが継続的に存在しても、下位eligibleクラスに選択機会を残すためクラス間で回転して選ぶ。新規候補を作れる場合は少なくとも1件の有効な新規グループを試せる余地を確保することを目標とするが、完全依存グループ・mandatory evidence・上限・既存active batch gateを優先し、収まらない場合は理由付きdefer。既存Stateの履歴から安全に順位を計算し、新しい永続cursor/schemaは原則不要。同一Run再試行では決定的・重複なし。具体的な選択アルゴリズムは既存関数を再利用し、反復テストで公平性を証明する。

### 7.2 再観測・Binding

1. 現行の正規Discovery index定義から既存Candidateのindex/observed identity/target URLを照合する。旧proposedを取得許可の根拠にしない。
2. 現行のDiscovery index観測を共有し、必要なlinked pageを既存の同一Host/canonical URL検証内で取得する。旧Source IDがRegistry未登録でも正規Discoveryの検証済みbindingからのみ復元。任意URL fetchやHost拡大は禁止。
3. 既存CandidateのEvidence source IDs、全文SHA256、locator・excerpt SHA、exact target snapshot、revision/reobservation digest、現在のobserved candidate identityを検証する。依存関係は実在のCandidateと正規Registryから照合する。
4. 完全一致時のみ既存Candidate用Contextを形成する。Evidence変化・identity消失・scope変更時は旧Contextを合成しない。旧Reservation/Receiptは保持し、既存の正規historical accounting/revalidation経路が使える場合のみ利用。適用可能な正規経路がなければ理由付きHOLD/Owner判断。新しいEvidenceから正規生成した別Candidateは旧Candidateの置換ではない。
5. 既存Discoveryと再開で同じ観測を共有し、重複Candidateを作成・推論しない。現行Discovery上限（dependency-closed候補選択MAX_BATCH_CANDIDATES、linked page最大10、linked page総量32 MiB、Context抜粋予算等）を共通予算として適用し、別枠を増設しない。

### 7.3 Handoff

既存同一Run限定Handoff schema1と厳密なidentity検証を維持する（100 Candidate、32 MiB上限）。登録に必要なexact target source snapshotとregistration snapshot、observed identity、index情報、全mandatory Evidenceを失わない。optional expansionは残余容量でのみ。優先クラスと依存関係の選択結果を容量選択に反映する必要が実測/回帰で確認された場合に限り、現行のID順fitを限定是正する。依存componentのmandatory Contextが揃わない場合は採択せず、他の有効componentは進める。Handoff全体の容量増加、証拠切り詰めによるdigest偽装、cross-run Handoff再利用は禁止。

## 8. #72: Semantic Materializationの限定是正

### 8.1 根因の分類と隔離再現

§2の認証済み4件（2単独＋依存pair）を優先して固定master/State/Receipt/正規Evidence snapshotを使う再現テストを設計する。元のHandoffはcurate終了時に削除されるため、当時のexact bytesが得られない場合はその旨を記録し、現時点のWeb本文を当時の証拠とみなさない。原本がない場合は具体的な分岐をsynthetic fixtureで再現し、実Candidate固有原因とは区別する。隔離再現で本番State、Issue ledger、API、LLMへ書き込まない。

各componentを以下の境界で確認する。

- Candidate/receipt authenticationとassessment READY
- Candidate-scoped Contextからindex、observed candidate、registration/source snapshotの照合
- `_registration_target_excerpt` のexact source/URL/hash/locator、literal lifecycle証拠
- `registration.plan` のmodel identity、target scope、quote、source ID/duplicate conflict等
- dependency closure/topological order、component内working registryへの原子的な適用
- generated filesのwrite scope、canonical validation、render・tree/digest

個々の結果は `CONFIRMED_DEFECT` / `VALID_REJECTION` / `INSUFFICIENT_EVIDENCE` / `NOT_REPRODUCED` を区別。根因未確定の段階で特定検証を除去しない。実装不整合が確認された場合のみ最小修正。候補の生成誤りが根因なら入口で正規のIdentity判定を修正し、既存ID/Receiptを改変しない。

### 8.2 Materialization契約

- `knowledge_batch.plan_batch`、`knowledge_domains.plan_registration`、`registration.plan` の既存境界を維持。Candidate固有の認証済みEvidenceと現行のcanonical working registryを混同しない。
- groupは実在するdependency/conflict closureで構成し、全memberの認証・Evidenceが有効なときだけ全体を計画する。missing dependency、cycle、混合domain不整合は既存契約に従い拒否。依存を削除して親なしで子を採択しない。
- 独立componentは不正componentに汚染されない。失敗したgroupの中間Registryを次groupへ渡さない。成功groupのみ既存working context更新とwrite-scope検証を経る。
- Source/Target ID競合、duplicate scoped source、literal model名・lifecycle・Scope不一致は保持すべき拒否。候補の正規の再評価以外で旧ADOPTの適用範囲を拡張しない。
- 既存registration write paths、Batch file/record/expected-tree digest、Trusted CIを維持。認証済みvalid componentのみ既存prepare_batchへ。PR #74や既存adoptionsを書き換えない。

### 8.3 診断

現行のgeneric reasonを互換fallbackとして維持。必要に応じて、既知の内部定数に限定したreasonを追加する（例: `registration_source_snapshot_missing`, `registration_target_evidence_missing`, `registration_target_evidence_mismatch`, `dependency_missing`, `registration_scope_rejected`, `registration_registry_conflict`）。具体的に追加する理由は再現で確認されたものに絞る。外部文字列や例外messageをそのまま通さず、固定allowlistへmappingする。未知例外はgenericのままfail-closed。Candidate IDs/Source IDs、stage、理由、選択/繰越数のみ報告。既存監視の機械可読summaryは後方互換を維持する。

## 9. 変更範囲・設計上の裁量

| 領域 | 想定ファイル | 許容される変更（実装承認後） |
|---|---|---|
| 観測/再開制御 | knowledge_pipeline.py | Source skipとeffect fence分離、complete-group fairness、必要最小限のdiagnostics |
| Discovery/Handoff | knowledge_github.py | 既存候補の優先観測、共通予算・binding検証・必要な場合だけfit順序 |
| Materialization | knowledge_domains.py, knowledge_batch.py, registration.py | 確認済み根因のみ、bounded reason mapping、dependency/registry整合 |
| Curator/State | knowledge_curator.py, knowledge_state.py | 原則変更不要。正規契約の不整合が再現された場合のみ限定変更、権限/状態モデルの変更は別判断 |
| Tests/docs | tests/既存関連suite、docs/KNOWLEDGE_PIPELINE.md | regression fixtures、更新された動作契約の記述 |

Workflow定義、Control、Secrets、Variables、Provider設定、既存State/adoption/ledger、Pages/Health、共有Release基盤は変更対象外。必要性が生じた場合は勝手に拡大せずHuman Ownerに理由と影響を報告する。既存API/State schemaを維持する。設計上の関数名・内部データ構造は実装裁量。

## 10. Acceptance / Verification

| ID | 実装Task内の完了条件（承認後・隔離テスト） |
|---|---|
| AC-01 | 本番相当のSTALE_MASTER + UNAVAILABLE混在10 Source fixtureで、安全なeligible通常観測が実行される。ineligible source、既存保護枠・上限・active batch gateは維持 |
| AC-02 | UNAVAILABLE/CONFLICT/PENDINGの未認証Maintenance効果・同一cohort再staging・既存BATCHED replayが発生しない。正規AUTHENTICATED回復は退行しない |
| AC-03 | SOURCE_REGISTER/MODEL_REGISTER/MODEL_LIFECYCLE_UPDATEの既存RESERVEDおよびCURATED/READYが再観測選択される。同一条件の複数Run fixtureで低優先・独立groupにも機会があり、oversize/blocked groupで他が永久停止しない。予算内で理由付き繰越 |
| AC-04 | unchanged evidenceで既存Receipt正規認証・精算へ進む。pending/changed/invalid receiptとCONSUMEDを区別。追加推論・消費・旧ID上書きなし。新規推論は既存ルールの正規新規予約だけ |
| AC-05 | 固定4件について得られる証拠で拒否経路を特定・分類する。実際のsnapshot欠落は明示し、個別根因を断定しない。最小の確認済み不具合に対して再現テストを追加 |
| AC-06 | 有効な単独登録と依存付きSOURCE_REGISTER→MODEL_REGISTERが正規auth済みfixtureでmaterializeし、既存batch plan/prepareのmock経路に到達。生成ファイル・digest・Registry validationを確認。実Candidateが全て正当拒否でも有効fixtureの成功で評価 |
| AC-07 | 不正Quote/target/URL/hash/locator、lifecycle不一致、重複、missing/cyclic/mixed dependency、変更Evidenceは引き続き拒否。失敗componentの部分効果・raw exception漏洩なし |
| AC-08 | PR74固定PUBLISHED fixtureのbyte/identity不変と既存historical settlement・canonical merge/publication回帰を確認。実本番は触らない |
| AC-09 | Control/CAS競合、stale master/epoch/policy、Handoff identity/size、quota/無料Provider/CI gateの既存回帰を維持。通常Fetch10/保護2、Discovery/Handoffの既存上限を超えない |
| AC-10 | 本番受入（別承認）：修正masterで安全な通常Source Fetch、既存Receipt/Context再開、正当なSemantic Batch生成を観測。Merge・Publication・Settlementは#51の全体受入として証拠を確認 |

AC-01〜09は実装完了判定用。AC-10は別の本番受入であり、PR作成時に未実行でもその事実を明示する。全HOLD/全Findingゼロを要求しない。実行予定の既存検証: `python compass.py validate`、`python compass.py render --check`、`python -m unittest discover -s tests -v`、変更に対応する既存対象suite、既存CIに定義された追加検証。テストは今回実行していない。後続実装時に固定baseline、正負の回帰、現実の証拠とsynthetic fixtureを区別する。

## 11. 実装後の運用観測と判断

- 観測: 通常Fetch数と選択/skip理由、Context resume選択/成功/繰越、Receipt認証/settlement、materialization omission、Batch作成、API試行/Quota、PUBLISHED維持。日次変動を踏まえ、件数だけで回帰と断定しない。
- 成功: 正当なSemantic componentが既存経路でBatch計画・準備へ進む。旧Evidenceが失効した場合は正当にHOLDでき、無関係な新規候補は進む。
- 限定前進: 一部候補が正当拒否/証拠不足でも、有効な候補の経路が正常で安全性を保てるならOwner判断で進める。
- 停止: authority/State破損、重複精算、未認証効果、予算超過、Publication退行が観測された場合は該当Mutationをfail-closed。無関係な安全な作業まで自動停止しない。既存master変更や固定証拠不一致があれば再照合し、設計範囲を超える変更が必要ならOwner判断。
- 運用上の時間差: GitHub schedule遅延は#64の別課題。追加手動Dispatch・Upstash切替は別承認。

## 12. Task boundary / Human Owner checkpoint

今回: `DESIGN_PROPOSED`。成果物は本Markdown。B案選択済み、詳細設計承認待ち。Repository保存、Commit、Push、実装計画作成、実装、テスト実行、Issue更新、本番操作は未実施。実装時には最新master/State、未マージPR、既存worktreeを再確認する。設計の前提が変化していない限り、追加独立レビューや調査Taskを機械的に要求しない。

設計承認後はwriting-plansによる実装計画を作成する。実装開始は別承認。後続Taskは原則1 PR（変更を論理的に分離してテスト）。根因に応じPR分割が必要ならOwner判断。PR作成・Merge・本番Dispatch・環境変更は各承認範囲のみ。実装Task完了時は達成事項、残余リスク、未実行項目、証拠、Merge判断を提示して停止し、Findingゼロを目的化しない。

## 13. 参照証拠

- Issues: [#68](https://github.com/yohi/agent-compass/issues/68)、[#72](https://github.com/yohi/agent-compass/issues/72)、[#51](https://github.com/yohi/agent-compass/issues/51)
- Runs: [49242831438](https://github.com/yohi/agent-compass/actions/runs/49242831438)、[49563093663](https://github.com/yohi/agent-compass/actions/runs/49563093663)、[49757243676](https://github.com/yohi/agent-compass/actions/runs/49757243676)、[49943143562](https://github.com/yohi/agent-compass/actions/runs/49943143562)
- Code: [knowledge_pipeline.py](https://github.com/yohi/agent-compass/blob/665bd8c16aceb9ab5771d44d0c168c693c83d4fe/knowledge_pipeline.py)、[knowledge_github.py](https://github.com/yohi/agent-compass/blob/665bd8c16aceb9ab5771d44d0c168c693c83d4fe/knowledge_github.py)、[knowledge_curator.py](https://github.com/yohi/agent-compass/blob/665bd8c16aceb9ab5771d44d0c168c693c83d4fe/knowledge_curator.py)、[knowledge_batch.py](https://github.com/yohi/agent-compass/blob/665bd8c16aceb9ab5771d44d0c168c693c83d4fe/knowledge_batch.py)、[knowledge_domains.py](https://github.com/yohi/agent-compass/blob/665bd8c16aceb9ab5771d44d0c168c693c83d4fe/knowledge_domains.py)、[registration.py](https://github.com/yohi/agent-compass/blob/665bd8c16aceb9ab5771d44d0c168c693c83d4fe/registration.py)
- Durable receipts: [#27](https://github.com/yohi/agent-compass/issues/27)（§2.2のcomment IDs）。Historical Publication PR [#74](https://github.com/yohi/agent-compass/pull/74)、[#75](https://github.com/yohi/agent-compass/pull/75)
