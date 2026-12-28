# Local inference acceleration and public SQL evaluation

This workflow extends the isolated acceptance setup in `sql-reliability.md`.
It reads the existing Qwen2.5-7B-Instruct weights. It does not alter weights,
quantization, SQLBot database permissions, or any other project deployment.

## Inference profiles

The isolated adapter is in the parent validation directory at
`model_runtime/serve_model.py`, outside this Git checkout. Keep its saved
pre-change copy and the measured output directory when moving the setup.

- `legacy`: original CPU offload mapping; 128-token prefill chunks.
- `gpu-head`: GPU output layer, original CPU embedding offload hook;
  512-token prefill chunks.
- `resident-embedding`: GPU output layer, CPU-resident embedding lookup;
  transfer only selected vectors to GPU, with 512-token prefill chunks.

The resident embedding removes Accelerate's embedding weight offload hook,
materializes the same CPU weight, and wraps lookup to preserve the input
device of its output. It does not quantize or edit the embedding weights.
CPU/CUDA lookup equality and real frozen prompts must pass before using it.
The adapter's default is still `legacy`, so profile selection is explicit.

From the parent validation directory, start one adapter at a time:

```powershell
$env:SQLBOT_VALIDATION_OUT = (Join-Path $env:LOCALAPPDATA 'olist-business-qa/SQLBot本地运行_20261024')
$env:SQLBOT_INFERENCE_PROFILE = 'resident-embedding'
python '.\model_runtime\serve_model.py'
```

The existing Python environment is only a dependency runtime; do not install
into it. Additional task-local dependencies live in separate validation
directories. The adapter reads the private existing `validation.env` key.
Never publish that file or client state files. Wait for `MODEL_READY` before
requests. For rollback, stop only the verified adapter PID and restart with
`SQLBOT_INFERENCE_PROFILE=legacy` and a new output directory. Do not delete
SQLBot volumes. The service is an isolated validation adapter, with one request
at a time, 8192 input tokens and at most 1536 generated tokens.

## Public paired component evaluation

Source: [BIRD Mini-Dev](https://github.com/bird-bench/mini_dev) and
[canonical dataset](https://huggingface.co/datasets/birdsql/bird_mini_dev),
CC BY-SA 4.0. Record the canonical revision and database archive SHA-256.
Attribute BIRD when sharing derived benchmark material, and preserve its
share-alike license. Do not put downloaded databases in the source checkout.

`tools/benchmark_public_sql.py` compares a compact schema/question/evidence
prompt with the same prompt plus this checkout's frozen reliability bundle.
It is not a comparison against SQLBot's complete upstream prompt or pipeline.
It tests real generation, the existing AST guard and one bounded repair, and
read-only SQLite execution. It does not measure chart generation, permissions,
schema retrieval or conversational follow-ups. Those need system acceptance.

The pilot selects five questions per database from 500 canonical questions,
ranking `sha256(sqlbot-public-v1:db_id:question_id)` independently of answers.
The manifest freezes all 55 selected indices before the first generation.
Both arms receive official external knowledge, with no row samples or gold SQL.
Both use greedy decoding and a 768-token output cap. The plain arm has one
generation; the guarded arm permits one repair for an AST rejection. JSON
recovery and safety examples are part of the guarded bundle. This measures
the bundle, not the isolated causal contribution of the guard.

The evaluator opens each database with `mode=ro&immutable=1`, query-only mode
and a restrictive authorizer; it blocks mutations, ATTACH, PRAGMA and file/
extension functions. It applies a 15-second SQLite VM timeout and a 10,000-row
result cap equally to gold and predicted queries. Any invalid/timed-out gold
is reported separately, with the selected denominator retained in reporting.

Result comparison preserves column order and duplicate counts. Outer gold
ORDER BY requires the same row order; otherwise rows are matched as a multiset.
Integer-to-integer comparison is exact; floating-point tolerance is
`rel_tol=1e-6, abs_tol=1e-6`. NULL is distinct from zero.
Empty-result matches are reported. This stricter local execution comparison is
not the official BIRD leaderboard evaluator, a semantic equivalence proof, or
test-suite accuracy over multiple database variants. Tie order, alternative
projections, gold annotation errors and accidental matches on one database
remain limitations. Public availability cannot rule out model pretraining
contamination; independence here means no project tuning on selected items.

Run the existing tests first in a Python environment with pytest and SQLGlot:

```powershell
python -m pytest tests/test_public_sql_evaluator.py tests/test_sql_reliability.py -q
python tools/benchmark_public_sql.py --out (Join-Path $env:LOCALAPPDATA 'olist-business-qa/SQLBot推理加速与公开评测_20261024')
```

The external `prepare_public_benchmark.py` freezes source data and selection.
The evaluator verifies all data hashes and freezes its own code plus guard hash
before generation. Resume skips recorded cases; it never regenerates failed
cases to improve reported scores. Do not tune prompts, rules or sample choice
after observing this pilot and still call the rerun an independent holdout.

## Fresh schema-grounding holdout

`tools/benchmark_grounded_sql.py` uses a separately frozen selection: 55 new
questions (five per database), excluding all 60 questions used in the preceding
component and full-system pilot. Five additional disjoint debit-card questions
are reserved for the normal PostgreSQL SQLBot API path. Dataset hashes and
membership are frozen before development; no new answers are used for tuning.

The registered component arms are `previous_broad`, `plain`, and `schema_guard`,
rotated per question. They use the same model, quantization, inference profile,
768 output-token limit and read-only SQLite scorer. The former broad policy is
loaded from its hash-verified pre-change source. Plain uses one call; both guard
policies allow at most two. Candidate generation uses the same compact contract
as the application. This compares complete prompt/check/repair bundles, not an
isolated causal ablation of the field checker. Full API latency additionally
includes keyword selection, schema handling and chart generation.

The runner freezes its code and both current checkers before the first new
generation. Resume skips existing case files including failed answers. Do not
change model prompts, candidate checks or selection after seeing this holdout.
Report all selected cases, scorable references, executable results, correct
results, refusals, repair counts and paired gains/losses. A blocked query is an
incorrect answer for accuracy, not a success. Gold queries exceeding the resource
limit are unscorable and remain visible in the selected denominator.

PostgreSQL full-system answers are compared with the official same-version
PostgreSQL gold SQL, executed with the read-only role. Original SQLite references
and row hashes check migration parity. Numeric strings are converted only when
SQLBot declares their fields numeric, using the tested API transport adapter.
The old tuned retail and public cases remain development evidence and must not
be combined with the new holdout accuracy.

The subsequent semantic-context round reserves another 55 component questions
and five full-system questions, excluding all previous 120 evaluated questions.
Its three arms are frozen previous schema grounding, metadata only, and metadata
plus the question contract. Source metadata consists of SQLite DDL and official
same-revision database-description CSVs; gold SQL and expected rows never enter
generation. Primary keys describe row grain rather than a guessed aggregate.
Relevant descriptions are selected deterministically within a 6,000-character
budget and attached only to actual columns. All three arms allow at most two
calls and use the same 768 output-token budget and strict scorer. This ablates
metadata against the prior bundle and the additional scope contract, without
claiming that any one observed difference proves general SQL correctness.

`tools/benchmark_semantic_sql.py --development` uses only six previously evaluated
cases; the normal mode uses the frozen new selection and freezes candidate code.
Do not tune on the latter results or overwrite recorded failures. Full API tests
use official PostgreSQL references and remain a separate five-case measurement.
