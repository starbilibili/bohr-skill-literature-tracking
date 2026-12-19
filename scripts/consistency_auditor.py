from contract_compiler import *
from watch_inventory import scan
from harness_core.skill_runner import STEPS, StateManager


GATE_HINTS = {
    1: "Restore sealed stage artifacts and rerun delta_dedup_and_lifecycle --rollback-verify.",
    2: "Rerun watermark_and_query_auditor and delta_dedup_and_lifecycle so rules/clusters match.",
    3: "Re-project result.json against case output_contract via contract_compiler.",
    4: "Fix unverified counts/quotes/overclaims in alert_payload/draft, then reconcile and recompile.",
    5: "Recompile so CSV exports, next_watermark_snapshot.json, and repro_watch_run.py match.",
    6: "Recompile report.md with --append-missing-claims so all claim chains are present.",
    7: "Keep tool_trace.json complete and verify rollback_verification.json.",
    8: "Regenerate final_reply_brief.md (<=400 tokens) and honest status.",
}


def _sync_state(w, inv, o, status, ok, notes, errors, passed):
    try:
        mgr = StateManager(w)
        if not ok and not mgr.exists():
            return
        mgr.init_or_load(
            skill_dir=ROOT,
            input_dir=Path(inv["input"]),
            output_dir=o,
            case_id=inv["case_id"],
        )
        if ok:
            st = mgr.record_step_ok(
                "audit",
                artifacts={"gate_report": "gate_report.json"},
                next_cmd="",
                status=status,
                advisory_issues=list(notes)[:20],
                case_id=inv["case_id"],
            )
            st["completed_steps"] = list(STEPS)
            mgr.save(st)
        else:
            acc = ErrorAccumulator("audit")
            for msg in errors:
                parts = msg.split(" ", 2)
                gnum = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
                acc.add(f"GATE_{gnum or 0}", msg, path="$", fix_hint=GATE_HINTS.get(gnum, "Inspect gate_report.json."))
            mgr.record_step_fail("audit", acc, next_cmd='python3 -B "$S/scripts/skill_runner.py" status --work "$W"')
    except (OSError, ValueError, KeyError):
        pass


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
        logs = lines(trace_file(w))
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
        full_ref = out.get("result_full_ref")
        full_path = o / INDEX_RESULT_FULL_REL
        if full_ref is not None or full_path.exists():
            require(
                (full_ref is None or full_ref == INDEX_RESULT_FULL_REL)
                and full_path.is_file(),
                "result_full index drift",
            )
            full_p = readable(full_path)
            require(full_p.stat().st_size <= OUTPUT_MAX_FILE_BYTES, "result_full size")
            full_obj = as_dict(load(full_p))
            require(full_obj.get("case_id") == inv["case_id"], "result_full case_id")
            require(
                not validate_against_contract(
                    with_status(full_obj, schema, success), schema, notes
                ),
                "result_full contract",
            )
        require(sum(1 for _ in o.rglob("*")) <= OUTPUT_MAX_FILES, "output file count")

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
            and len(text) <= BRIEF_MAX_CHARS
            and estimate_tokens(text) <= BRIEF_MAX_TOKENS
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
    fallback_schema = load(ROOT / "schemas/result_fallback.schema.json")
    try:
        eff_schema = schema or fallback_schema
        final = (
            downgrade(result, eff_schema, errors)
            if errors
            else with_status(result, eff_schema, success)
        )
    except Exception:
        final = downgrade(result, fallback_schema, errors)
    ok = not errors
    status = "complete" if success and ok else "partial"
    advisory = notes + as_list(cand.get("advisory_issues")) + as_list(as_dict(cand.get("lock")).get("advisory_issues"))
    record = dict(
        gates_passed=passed,
        gates_passed_count=len(passed),
        gates_total=8,
        gates={str(j): (j in passed) for j in range(1, 9)},
        ok=ok,
        status=status,
        blocking_issues=errors,
        advisory_issues=advisory,
        fix_hints=[
            GATE_HINTS.get(j, "Inspect gate_report.json")
            for j in range(1, 9)
            if j not in passed
        ],
        candidate_sha256=digest(cand),
    )
    if result_bytes(final) > RESULT_MAX_BYTES:
        full_p = o / INDEX_RESULT_FULL_REL
        if not full_p.exists() and result_bytes(result) <= OUTPUT_MAX_FILE_BYTES:
            write(full_p, result)
        final, _, _ = compact_result(
            final,
            eff_schema,
            notes,
            target_bytes=RESULT_MAX_BYTES,
            threshold_bytes=RESULT_MAX_BYTES,
        )
        if not errors:
            final = with_status(final, eff_schema, success)
    full_p = o / INDEX_RESULT_FULL_REL
    if full_p.is_file():
        full_obj = as_dict(load(full_p))
        try:
            full_final = (
                downgrade(full_obj, eff_schema, errors)
                if errors
                else with_status(full_obj, eff_schema, success)
            )
        except Exception:
            full_final = downgrade(full_obj, fallback_schema, errors)
        if result_bytes(full_final) <= OUTPUT_MAX_FILE_BYTES:
            write(full_p, full_final)
    write(w / "gate_report.json", record)
    write(o / "gate_report.json", record)
    write(o / FILES[0], final)
    if p and r:
        write(o / FILES[5], brief(p, r["conservation_summary"], status))
    diag_path = w / "partial_diagnostics.json"
    diag = load(diag_path) if diag_path.is_file() else {}
    if ok:
        diag.update(
            stage="audit",
            case_id=inv["case_id"],
            status=status,
            pipeline_status="complete",
            superseded_by="audit_pass" if status == "complete" else "audit_honest_partial",
            gates_passed=len(passed),
            gates_total=8,
            blocking_issues=[],
            advisory_issues=advisory[:20],
            uncomputed_required_fields=[],
            bootstrap_only=False,
            bootstrap_placeholder_only=False,
            result_fallback=False,
            next_cmd="" if status == "complete" else 'python3 -B "$S/scripts/skill_runner.py" status --work "$W"',
            timestamp=now(),
        )
    else:
        diag.update(
            stage="audit",
            case_id=inv["case_id"],
            status="partial",
            pipeline_status="blocked",
            gates_passed=len(passed),
            gates_total=8,
            blocking_issues=errors[:20],
            timestamp=now(),
        )
    write(diag_path, diag)
    _sync_state(w, inv, o, status, ok, advisory, errors, passed)
    trace(w, "consistency_auditor", cand, record)
    if ok:
        write(o / FILES[4], lines(trace_file(w)))
    print(dump(record)[:480])
    if errors:
        sys.exit(2)


if __name__ == "__main__":
    execute(main)
