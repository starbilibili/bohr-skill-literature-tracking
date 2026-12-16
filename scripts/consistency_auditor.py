from contract_compiler import *
from watch_inventory import scan


def main():
    a = parser("case", "output").parse_args()
    w = a.work
    o = a.output
    errors = []
    notes = []
    passed = []
    schema = {}
    cand = {}
    out = {}
    success = False

    def gate(j, fn):
        try:
            fn()
            passed.append(j)
        except Exception as e:
            errors.append(f"Gate {j} {str(e)[:210]}")

    def first():
        nonlocal cand, inv, p, d, n, r, payload, out, schema, success, logs, manifest
        inv = load(w / "watch_inventory.json")
        try:
            cand = as_dict(load(w / "candidate.json"))
        except (ValueError, OSError):
            cand = {}
        out = as_dict(load(o / FILES[0]))
        check_io(a, inv)
        schema, _ = contract(load(a.case))
        require(isinstance(cand.get("result"), dict), "damaged candidate")
        p = load(w / "watch_plan.json")
        d = load(w / "delta_dedup_results.json")
        n = load(w / "next_watermark_snapshot.json")
        r = load(w / "reconciled_alerts.json")
        payload = load(w / "alert_payload.json")
        success = not limits(inv, d)
        logs = lines(w / "tool_trace.jsonl")
        manifest = load(w / "snapshot_manifest.json")
        inventory(w)
        require(
            list(scan(Path(inv["input"]), inv["exclude"])) == manifest["files"]
            and manifest["assets"] == inv["assets"],
            "input drift",
        )
        for key, f in [
            ("delta", "delta_dedup_results"),
            ("reconcile", "reconciled_alerts"),
            ("manifest", "snapshot_manifest"),
        ]:
            require(cand[key + "_sha256"] == sha(w / (f + ".json")), key + " drift")
        require(
            cand["case_id"] == inv["case_id"] == load(a.case)["case_id"]
            and cand["lock"]["plan_sha256"] == digest(p),
            "identity drift",
        )
        require(
            next(x for x in reversed(logs) if x["tool"] == "contract_compiler")[
                "candidate_sha256"
            ]
            == sha(w / "candidate.json"),
            "candidate drift",
        )

    inv = p = d = n = r = payload = manifest = {}
    logs = []

    def second():
        v, q = verify(w)
        expected, _ = compute(v, q)
        require(cand["lock"] == load(w / "rules_lock.json"), "lock drift")
        require(expected["clusters"] == d["clusters"], "retraction or metadata drift")
        if "incremental_alerts" in out:
            require(
                out["incremental_alerts"] == cand["result"]["incremental_alerts"],
                "alert tamper",
            )

    def third():
        require(out.get("case_id") == inv["case_id"], "case_id")
        mistakes = validate_against_contract(
            with_status(out, schema, success), schema, notes
        )
        require(not mistakes, str(mistakes[:4]))

    def fourth():
        draft = readable(w / "draft.md").read_text()
        expected, s = reconcile(w, payload, draft)
        require(
            expected == r
            and s == readable(w / "verified_watch_snippet.md").read_text(),
            "reconciliation drift",
        )
        require(
            cand
            == build(
                w,
                inv,
                p,
                d,
                n,
                payload,
                r,
                s,
                draft,
                cand["projection"],
                cand["append"],
            ),
            "candidate rebuild",
        )
        require(with_status(out, schema, False) == cand["result"], "result mismatch")

    def fifth():
        for f, t in export(inv, p, d, n, r).items():
            require(readable(o / f).read_bytes() == t.encode(), f + " drift")
            if f.endswith(".py") or f.startswith("next"):
                require(sha(w / f) == sha(o / f), f + " work drift")
        proc = subprocess.run(
            [sys.executable, "-B", "-I", str(o / "repro_watch_run.py")],
            capture_output=True,
            timeout=60,
        )
        require(
            proc.returncode == 0 and digest(d).encode() in proc.stdout, "replay failed"
        )

    def sixth():
        text = readable(o / FILES[1]).read_text()
        require(
            text == cand["report"]
            and all(chain(x) in text.splitlines() for x in r["claims"]),
            "report evidence chain",
        )

    def seventh():
        exported = load(o / FILES[4])
        require(exported and logs[: len(exported)] == exported, "trace mismatch")
        require(
            all(
                x["replay_cmd"] and x["input_sha256"] and x["output_sha256"]
                for x in logs
            ),
            "missing trace fields",
        )
        for name, v in [
            ("watch_inventory", inv),
            ("watermark_query_audit", cand["lock"]),
            ("delta_dedup_and_lifecycle", d),
            ("alert_and_evidence_reconciler", r),
            ("contract_compiler", cand),
        ]:
            require(
                next(x for x in reversed(exported) if x["tool"] == name)[
                    "output_sha256"
                ]
                == digest(v),
                name + " missing",
            )
        require(
            all(
                x["tool"]
                in (
                    "watch_feed_inspect",
                    "tool_runner",
                    "consistency_auditor",
                    "watch_rollback_verify",
                )
                for x in logs[len(exported) :]
            ),
            "unexpected trace",
        )
        back = load(w / "rollback_verification.json")
        require(
            back
            == dict(
                verified=True,
                hash_match_rate=1.0,
                delta_sha256=sha(w / "delta_dedup_results.json"),
                original_sha256=digest(inv["previous_snapshot"]),
            )
            and any(
                x["tool"] == "watch_rollback_verify"
                and x["output_sha256"] == digest(back)
                and x.get("verified")
                and x.get("hash_match_rate") == 1
                for x in logs
            ),
            "rollback proof",
        )

    def eighth():
        require(r["uncertainty"] and cand["complete"] == success, "uncertainty")
        require(
            out in (cand["result"], with_status(cand["result"], schema, success)),
            "dishonest status",
        )
        text = readable(o / FILES[5]).read_text()
        verify_watch_numbers(text, r["conservation_summary"])
        require(not overclaim_scan(text), "brief overclaim")
        require(
            text
            and len(text) <= 2500
            and text
            in [
                brief(p, r["conservation_summary"], s)
                for s in (["partial", "complete"] if success else ["partial"])
            ],
            "brief drift",
        )

    for j, fn in enumerate(
        (first, second, third, fourth, fifth, sixth, seventh, eighth), 1
    ):
        gate(j, fn)
    if not inv or inv.get("output") != str(o) or inv.get("work") != str(w):
        raise ValueError("unsafe audit roots")
    result = (
        as_dict(cand.get("result"))
        or out
        or dict(case_id=inv.get("case_id"), uncertainty=["missing candidate"])
    )
    try:
        final = (
            downgrade(result, schema, errors)
            if errors
            else with_status(result, schema, success)
        )
    except Exception:
        final = downgrade(result, {}, errors)
    status = "complete" if success and not errors else "partial"
    record = dict(
        gates_passed=passed,
        status=status,
        blocking_issues=errors,
        advisory_issues=notes + as_list(cand.get("advisory_issues"))
        + as_list(as_dict(cand.get("lock")).get("advisory_issues")),
        candidate_sha256=digest(cand),
    )
    write(w / "gate_report.json", record)
    write(o / FILES[0], final)
    if p and r:
        write(o / FILES[5], brief(p, r["conservation_summary"], status))
    trace(w, "consistency_auditor", cand, record)
    if not errors:
        write(o / FILES[4], lines(w / "tool_trace.jsonl"))
    print(dump(record)[:480])
    if errors:
        sys.exit(2)


if __name__ == "__main__":
    execute(main)
