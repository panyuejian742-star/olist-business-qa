"""Exercise SQLBot's metric compiler against a fresh Olist PostgreSQL database.

The questions and expected values come from the frozen evaluation protocol.
Only the structured model plan is supplied. No API, model or credentials.
"""
import argparse
import ast
import hashlib
import json
import subprocess
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

HERE = Path(__file__).resolve().parent
V21 = HERE.parents[1] / "v21"
SQLBOT = V21 / "SQLBot"
PROFILE = SQLBOT / "tools/business_profiles"


def stable_inputs(paths, root, previous=None):
    observed = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in paths}
    if previous is not None and previous != observed:
        raise RuntimeError("Source changed during evaluation. Rerun on a stable checkout.")
    return observed


INPUTS = (SQLBOT / "backend/apps/db/metric_query.py", PROFILE / "olist_views.sql",
          PROFILE / "olist.json", V21 / "acceptance/source_manifest.json",
          SQLBOT / "tools/local_deploy/seed_database.py", HERE.parent / "protocol.json",
          SQLBOT / "backend/apps/db/fact_metrics.py", SQLBOT / "backend/apps/db/spoken_scope.py",
          HERE / "postgres.mjs", HERE / "package-lock.json", HERE / "replay.py")
INITIAL = stable_inputs(INPUTS, V21.parent)
sys.dont_write_bytecode = True
sys.path.insert(0, str(SQLBOT / "backend"))
from apps.db import metric_query as mq

if Path(mq.__file__).resolve() != INPUTS[0]:
    raise ImportError("Expected the compiler from this checkout")

CATALOG = json.loads((PROFILE / "olist.json").read_text("utf-8"))["metric_catalog"]
PROTOCOL_SHA = "5a0d4f435d2e7b6a4897ef09984ac507fbb9a3e8759c7504c6dcc6216c9377f3"


def cases():
    path = HERE.parent / "protocol.json"
    raw = path.read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(raw).hexdigest() != PROTOCOL_SHA:
        raise ValueError("Expected the original 26 + 12 evaluation protocol")
    all_cases = json.loads(raw)
    history = {}
    for item in all_cases["archive"] + all_cases["heldout"]:
        parent = item.get("parent")
        item["history"] = history[parent] if parent else []
        history[item["key"]] = item["history"] + [item["question"]]
        yield item
    # Split the two historical two-column questions into equivalent two-turn
    # conversations. Exchanging just the metric must not widen the order set.
    for key, origin, first in (
        ("C01", "E13", "2017年10月MG州订单支付总额超过160BRL的已送达订单数是多少？"),
        ("C02", "E16", "2018年7月SP州订单支付总额小于190BRL的已送达订单数是多少？"),
    ):
        anchor = next(c for c in all_cases["archive"] if c["key"] == origin)
        column = anchor["metrics"].index("gmv")
        yield dict(key=key, history=[first], question="那商品成交额呢？", metrics=["gmv"],
                   first_count=anchor["reference_rows"][0][anchor["metrics"].index("orders")],
                   reference_rows=[[anchor["reference_rows"][0][column]]], kinds=["money"])


def compile_case(case):
    q = case["question"]
    history = case["history"]
    try:
        refusal = mq.policy_refusal(q, CATALOG)
        if refusal:
            return {"refusal": refusal}
        scope = mq.resolve_scope(q, history, CATALOG)
        mq.planner_task(q, history, CATALOG, scope)
        metrics = case.get("metrics") or [case.get("metric")]
        if case.get("reason"):
            # The published boundaries must be rejected before a plan is trusted.
            return {"unexpected": "boundary accepted"}
        supplied = {"metrics": metrics, "dimensions": [case["group"]] if case.get("group") else [],
                    "top": case.get("top"), "sort_by": metrics[0] if case.get("top") else None}
        parsed = mq.parse_plan(json.dumps(supplied), CATALOG, scope)
        answer = mq.compile_plan(parsed, scope, CATALOG)
        return {"sql": answer["sql"]} if answer["success"] else {"refusal": answer["message"]}
    except mq.MetricPlanError as error:
        return {"refusal": str(error)}


def matches(actual, expected, kinds):
    """Exact ordered rows, exact money and counts. Tolerance for averages only."""
    if len(actual) != len(expected):
        return False
    for row, reference in zip(actual, expected):
        if len(row) != len(kinds) or len(reference) != len(kinds):
            return False
        for got, target, kind in zip(row, reference, kinds):
            if got is None or target is None or isinstance(got, bool):
                return False
            if kind == "text":
                if got != target:
                    return False
            elif kind in {"ratio", "money", "count"}:
                try:
                    observed, ref = Decimal(str(got)), Decimal(str(target))
                    tolerance = Decimal("1e-9") if kind == "ratio" else 0
                    if not observed.is_finite() or abs(observed - ref) > tolerance:
                        return False
                except InvalidOperation:
                    return False
            else:
                raise ValueError(f"Unsupported value kind {kind}")
    return True


def read_source(folder):
    # Read constant declarations only. Importing seed_database would connect
    # to a live PostgreSQL service during module import.
    loader = SQLBOT / "tools/local_deploy/seed_database.py"
    syntax = ast.parse(loader.read_text("utf-8"))
    definitions = {n.targets[0].id: ast.literal_eval(n.value) for n in syntax.body
                   if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)
                   and n.targets[0].id in ("SCHEMA", "KEYS", "LINKS")}
    spec = json.loads((V21 / "acceptance/source_manifest.json").read_text("utf-8"))
    tables = {}
    for table, columns in definitions["SCHEMA"].items():
        name = f"olist_{table}_dataset.csv"
        receipt = spec["files"][name]
        path = folder / name
        if hashlib.sha256(path.read_bytes()).hexdigest() != receipt["sha256"]:
            raise ValueError(f"CSV hash mismatch: {name}")
        if [k for k, _ in columns] != receipt["columns"]:
            raise ValueError(f"Unexpected column order: {name}")
        tables[table] = dict(file=str(path.resolve()), rows=receipt["rows"], sha256=receipt["sha256"],
                             columns=columns, key=definitions["KEYS"][table])
    if len(tables) != 6:
        raise ValueError("Six original tables required")
    return {"tables": tables, "links": definitions["LINKS"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", required=True, type=Path, help="Original six Olist CSV files")
    parser.add_argument("--report", type=Path, help="New JSON receipt outside the source tree")
    args = parser.parse_args()
    if args.report and (args.report.resolve().is_relative_to(V21.parent) or args.report.exists()):
        parser.error("Use a new output path outside the repository")
    data = read_source(args.data)
    tests = {c["key"]: c for c in cases()}
    results = {key: compile_case(c) for key, c in tests.items()}
    data["queries"] = {k: v["sql"] for k,v in results.items() if "sql" in v}
    for key, case in tests.items():
        if "first_count" in case:
            first = compile_case(dict(history=[], question=case["history"][0], metrics=["orders"]))
            results[key]["first"] = first
            if "sql" in first:
                data["queries"][key + "_first"] = first["sql"]
    proc = subprocess.run(["node", str(HERE / "postgres.mjs")],
                          input=json.dumps(data).encode(), stdout=subprocess.PIPE,
                          timeout=240, check=True)
    engine = json.loads(proc.stdout)
    failed = []
    for key, case in tests.items():
        record = results[key]
        if "reason" in case:
            ok = any(word in record.get("refusal", "") for word in case["reason"])
        else:
            record["actual"] = engine["queries"].get(key, [])
            record["expected"] = case["reference_rows"]
            ok = matches(record["actual"], record["expected"], case["kinds"])
            if "first_count" in case:
                head = record["first"]
                head["actual"] = engine["queries"].get(key + "_first", [])
                head["expected"] = [[case["first_count"]]]
                head["pass"] = matches(head["actual"], head["expected"], ["count"])
                ok = head["pass"] and ok
        record["pass"] = ok
        if not ok:
            failed.append(key)
            print(key, case["question"], record)
    summary = dict(database=engine["database"], rows=engine["rows"], passed=len(tests)-len(failed),
                   total=len(tests), failed=failed, model_calls=0)
    hashes = stable_inputs(INPUTS, V21.parent, INITIAL)
    if args.report:
        with args.report.open("x", encoding="utf-8") as out:
            json.dump(dict(summary=summary, protocol=PROTOCOL_SHA, sha256=hashes, results=results),
                      out, indent=2, ensure_ascii=False)
    print(json.dumps(summary))
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main())
