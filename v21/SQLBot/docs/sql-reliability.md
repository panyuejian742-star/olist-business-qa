# SQL correctness guard and bounded regeneration

Based on SQLBot v1.10.2 (`aa41fc1033bb974a703df9200a98ec8b9eec5f25`).
This is an incremental modification of SQLBot. Its branding and license remain
unchanged. The existing image and sqlbot-xpack dependency are still required.

## Behavior

The initial generation prompt includes generic aggregation and anti-join
examples, safe alias naming, and retention of complete date ranges. Example
names are placeholders, not fixture tables or business answers.

Before generated SQL reaches permission processing, validate parseability and
check two known hazards:

* Aggregate expressions containing another aggregate/window in the same query
  level. Subquery aggregation and valid aggregate-over-aggregate windows remain
  accepted.
* `NOT IN (subquery)` without an explicitly provable non-null output column.
  A direct selected column with a mandatory `WHERE column IS NOT NULL` conjunct
  is proved. The proof can propagate through simple single-column CTE/derived
  projections using SQLGlot's lexical scopes. It does not propagate through
  joins, set operations, star/computed projections, or renamed CTE column lists.
  Joins may reintroduce NULL; nested CTE names are resolved in their own scopes.

The response parser can normalize literal newline, carriage return, and tab
characters inside strings of a single complete JSON object. It does not infer
missing syntax or change SQL text. Damaged payloads, duplicate keys in this
recovery path, additional objects, and other literal control characters are
not recovered. Original generated text remains in the model logs. Valid JSON
is left unchanged. All SQL checks still run after format recovery.

On a syntax error or hazard, preserve the original generation log and request one new complete
JSON answer using a compact repair prompt: schema, original question/answer,
business history, constraints, diagnostic and AST proposal. The large initial
generation examples are omitted from this repair call. If the second
answer is still hazardous, stop with an error. Model refusals and malformed JSON
do not cause automatic retries. There is no automatic retry of database errors.

The accepted answer then follows the existing table allowlist, row permissions,
read-only SQL checks, database execution, and chart pipeline. The database entry
point checks the final SQL again, including manually edited SQL and SQL changed
by permission processing. No SQL is rewritten automatically. No DDL, DB schema,
users, or permission configuration are changed by this patch.

For a direct single-column NOT IN subquery, its AST supplies a suggested
subquery with the projected column explicitly filtered for non-null values,
and a complete SQL proposal retaining the other clauses.
This preserves the existing subquery predicates. The suggestion is feedback
to the model, not an automatically executed rewrite. Non-column/complex
projections do not receive an invented candidate.

When a repair succeeds, its intermediate rejected answer and repair instructions
stay in the audit logs but are excluded from later business conversation history.
Failed records retain the existing history behavior. Repeated generation
guidance is stripped from prior user turns. Manual regeneration selects the
latest attempt for the same record. These history changes preserve the message
role/content of an otherwise identical message sent to the local OpenAI-compatible
model during a repair.

## Tests

Run in the backend's Python environment, from the repository root:

```sh
python -m pytest tests/test_sql_reliability.py -q
python -m pytest tests backend/tests --ignore=tests/test_minimax_integration.py -q
```

The focused tests include the actual orchestration block extracted with AST to
avoid model/startup dependencies. They validate one-retry and stop behavior,
successful-answer replacement, refusals, valid windows/subqueries, and a small
SQL NULL counterexample. They do not measure model accuracy. Real model and
PostgreSQL integration results are recorded separately in the local acceptance
output, with the original baseline retained.

## Local isolated deployment and rollback

From the parent validation directory on the user's Windows machine:

```powershell
docker compose -p sqlbot-review --env-file validation.env -f compose.validation.yaml -f compose.reliability.yaml up -d --no-build --pull never
```

The overlay mounts just three backend files read-only into the pinned image.
It uses the already isolated SQLBot volumes and localhost ports 18800/18801.
It does not start a model; the separately configured local model must be running
for new natural-language questions. Do not print or commit `validation.env`.

To run the existing local model with the isolated adapter (foreground command):

```powershell
$env:SQLBOT_VALIDATION_OUT = 'D:\AIProjects\outputs\SQLBot可靠性优化_20261023'
& 'D:\AIProjects\zhiyan-agent\.venv\Scripts\python.exe' '.\model_runtime\serve_model.py'
```

Wait for `MODEL_READY`. The adapter reads its existing key from the private
validation configuration and uses only the user's local model files. It has an
8192-token input limit and is intended for isolated acceptance, not as a
production inference server. Saved results remain browsable when it is stopped.

To restore the unmodified image while keeping the test database and history:

```powershell
docker compose -p sqlbot-review --env-file validation.env -f compose.validation.yaml up -d --no-build --pull never --force-recreate
```

Removing the overlay requires recreating the container; a restart alone does not
remove mounts. This procedure never deletes volumes. The pre-patch acceptance
files are frozen; later candidate conversations may add history to the same
isolated database.

## Schema binding and compact generation context

The current generation path uses a compact system contract and a JSON context
containing the actual schema, samples, business rules, glossary, curated
examples, custom instructions, language and configured outer row limit.
It removes the upstream default examples, repeated acknowledgements and
chart-driven default SUM rule. It does not remove user-curated examples or
authorization constraints. Historical verbose guidance is stripped from reused
business turns. A repair places its specific diagnostic after business history,
so it is the last instruction. Nested aggregate examples occur only in feedback
for that detected hazard, never in the general generation prompt.

`sql_grounding.py` binds table/column/CTE references with SQLGlot on an AST copy
using the provided M-Schema or CREATE TABLE definitions. It rejects unknown or
ambiguous fields, unresolved CTE outputs and joins without a predicate (unless
explicit CROSS JOIN). Valid correlation, windows, CTE aliases, USING, NATURAL and
old-style WHERE joins remain supported. PostgreSQL truncated timestamps compared
to incomplete YYYY-MM literals receive a targeted diagnostic. Qualifier output
is never executed: original model SQL goes through the existing table allowlist,
row permissions, read-only check and final execution entry.

These checks share the existing maximum of one model repair. A second failure
stops with its actual error; rejected SQL and both attempts remain in the audit
log. They do not introduce another retry loop or automatically rewrite SQL.

This local extension is verified on SQLite and PostgreSQL. Other SQLBot
database dialects have not received end-to-end acceptance. Metadata parsing is
conservative and can reject exotic identifiers or incomplete schemas. A valid
binding does not establish correct joins, fanout handling, business meaning,
grain or denominators. The tests include a correctly bound join that still
double-counts, to make that boundary explicit. ON 1=1 and explicit CROSS JOIN
are not certified semantically safe.

To enable the current isolated mounts, add the grounding overlay:

```powershell
docker compose -p sqlbot-review --env-file validation.env -f compose.validation.yaml -f compose.reliability.yaml -f compose.grounding.yaml up -d --no-build --pull never --force-recreate
```

The additional overlay mounts the new checker and the two prompt templates
read-only. Recreating from the base compose file restores the pinned image and
preserves database volumes and conversation history. After rollback the original
image's SQL generation behavior returns; do not assume the extra guards remain.

## Limits

### Source semantics and question scope

The next candidate preserves original database field comments when a custom
comment is empty, while keeping a non-empty custom comment as the override.
For internal PostgreSQL datasources it reads declared primary/foreign keys with
one parameterized catalog query. Only currently visible tables and columns can
enter the context; partial/hidden composite keys and cross-schema targets are
excluded. The query uses the datasource's existing connection and does not write
business data or persist guessed relationships. Metadata errors propagate;
missing key definitions are never replaced by inferred same-name links.

`sql_semantics.py` exposes row grain from declared primary keys, declared or
configured links with their provenance, relevant field definitions and fields
mentioned by the question. Foreign-key fanout warnings are advisory; they do not
establish the requested business formula. Explicit existing business rules remain
the only metric definitions. Public evaluation descriptions come from the frozen
official database-description CSV files, bound only to existing schema columns.

Current time is sent only for relative-time questions/rules. A question-scope
check can reject a recognizable calendar predicate on a temporal field when the
question and rules supply no time restriction. Monthly/yearly grain alone does
not mean current month/year. Business/inherited time constraints are preserved;
the absence check is disabled for follow-ups with history. It does not validate
every possible temporal expression, prove semantic equivalence, or determine an
ambiguous aggregation. All checks share the same single repair budget.
Explicit distinct/unique wording is highlighted in the question context, without
assuming every listing or every COUNT requires deduplication. Structural repairs
receive only the core schema/diagnostic; semantic appendices are supplied for
field/link and question-scope errors, avoiding unrelated repair context.

For a narrow missing-dimension case, an optional AST draft can use a unique
declared foreign key to a proven primary key. It uses LEFT JOIN to preserve
nullable source rows and qualifies original base columns to avoid new ambiguity.
No draft is produced for stars, derived scopes, existing joins, several possible
destinations or unproven key uniqueness. The draft appears only in repair input;
it is never executed directly. Model output must still pass all normal checks.

The additional local `compose.semantic.yaml` mounts the new module and datasource
schema builder. The existing db/llm mounts supply their corresponding updates.
Removing this overlay alone is insufficient to roll back because db/llm imports
also changed: restore the matching prior source bundle or recreate the pinned
base image with volumes retained. Recreating the base image removes these guards.

These are parse validation and conservative checks for two hazard classes, not a SQL equivalence
proof, complete schema analysis, or a general join-grain validator. A nullable
`NOT IN` might be intentional; it is rejected unless its null policy is made
explicit. Other ways of proving non-nullability may also be conservatively
rejected. Constant-list `NOT IN` and other anti-join forms are outside this rule.
The model can still produce executable but incorrect SQL. Business amounts,
date boundaries, ambiguity, performance and broader schema coverage require
independent validation. The extra model call adds latency when repair is needed.

The inherited frontend error-detail regression in `LogWithAi.vue` remains outside
this backend patch. Remote CI results and branch protection for these local
changes have not been verified. No production readiness claim is made.
