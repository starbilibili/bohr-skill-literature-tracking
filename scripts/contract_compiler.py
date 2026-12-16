from alert_and_evidence_reconciler import *

ALERT_FIELDS = "alert_id canonical_work_id lifecycle_category alert_priority title authors doi arxiv_id published_date indexed_date clock_basis source_feeds version_chain_from version_chain_to relevance_tier screening_rationale evidence_anchor evidence_quote missing_metadata_fields human_review_required reason_codes linked_claims".split()
AUDIT_FIELDS = "raw_record_id source_asset_id source_feed_type raw_title raw_doi raw_arxiv_id raw_published_date raw_indexed_date normalized_dedup_key canonical_work_id snapshot_match_status lifecycle_classification disposition_action suppress_push reason_codes linked_alert_id uncertainty_flags".split()
FILES = "result.json report.md incremental_alerts_table.csv dedup_and_lifecycle_audit.csv tool_trace.json final_reply_brief.md".split()


def csv_text(rows, keys):
    buf = io.StringIO()
    out = csv.writer(buf, lineterminator="\n")
    out.writerow(keys)

    def cell(v):
        s = dump(v) if isinstance(v, (dict, list)) else str(v)
        return "'" + s if s.lstrip().startswith(("=", "+", "-", "@")) else s

    for r in rows:
        out.writerow([cell(r.get(k, "")) for k in keys])
    return buf.getvalue()


def export(inv, p, d, n, r):
    by_id = {rid: x for x in d["clusters"] for rid in x["merged_raw_ids"]}
    audit = []
    for y, key in zip(inv["records"], d["raw_keys"]):
        x = by_id.get(y["raw_record_id"], {})
        action = (
            "reject"
            if not x
            else "merge"
            if y["raw_record_id"] != x["merged_raw_ids"][0]
            else "review"
            if x["human_review_required"]
            else "suppress"
            if x["suppress_push"]
            else "queue"
        )
        audit.append(
            dict(
                **{k: y[k] for k in AUDIT_FIELDS[:3]},
                **{
                    "raw_" + k: y[k]
                    for k in (
                        "title",
                        "doi",
                        "arxiv_id",
                        "published_date",
                        "indexed_date",
                    )
                },
                normalized_dedup_key=key,
                canonical_work_id=x.get("canonical_work_id", ""),
                snapshot_match_status=x.get("seen_in_snapshot_ref", []),
                lifecycle_classification=x.get(
                    "lifecycle_category", "corrupt_or_unparseable"
                ),
                disposition_action=action,
                suppress_push=action != "queue",
                reason_codes=x.get("reason_codes", ["CORRUPT"]),
                linked_alert_id=x.get("alert_id", ""),
                uncertainty_flags=x.get("missing_metadata_fields", []),
            )
        )
    return {
        FILES[2]: csv_text(r["alerts"], ALERT_FIELDS),
        FILES[3]: csv_text(audit, AUDIT_FIELDS),
        "repro_watch_run.py": portable(inv, p, d, n),
        "next_watermark_snapshot.json": dump(n) + "\n",
    }


def chain(x):
    return f"[{x['id']}] {x['text']} [{compact([x['anchor']] + as_list(x.get('anchors')))}]"


def report(inv, p, d, r, draft, s, append, rollback):
    sections = [
        "订阅与双时钟\n"
        + p["subscription_topic"]
        + "\n"
        + p["boolean_query"]
        + "\n"
        + dump(p["watermark_policy"])
        + "\n"
        + draft,
        "来源与缺失\n"
        + "\n".join(
            x["asset_id"] + " " + x["relpath"] + " " + str(x.get("records", ""))
            for x in inv["assets"]
        )
        + "\n"
        + dump(inv["issues"])
        + "\n"
        + dump(inv["feed_health_states"])
        + "\n"
        + dump(r["missing_metadata_fields"]),
        "归并与版本链\n强标识优先，弱匹配核对作者、年份和标题。\n"
        + "\n".join(
            x["canonical_work_id"]
            + " "
            + compact(x["merged_raw_ids"])
            + " "
            + x["lifecycle_category"]
            + " "
            + x["version_chain_from"]
            + " → "
            + x["version_chain_to"]
            for x in d["clusters"]
        )
        + "\n"
        + dump(d["advisory_issues"]),
        "提醒与待审\n"
        + "\n".join(
            f"- {x['canonical_work_id']} {x['title']} · {x['screening_rationale']} {x['reason_codes']} [{x['evidence_anchor']}] “{x['evidence_quote']}”"
            for x in r["alerts"]
        )
        + "\n"
        + dump(r["answers"]),
        "条目守恒与补回\n补回按入库时点核对。待审单列，不计入推送。\n" + s,
        "范围与人工核查\n仅覆盖本地快照，提醒不构成科学结论。未实际发送。\n"
        + dump(r["uncertainty"])
        + "\n"
        + " ".join(
            x["canonical_work_id"] for x in r["alerts"] if x["human_review_required"]
        ),
        "回放与证据\n~~~mermaid\nflowchart LR\n Snapshot --> Merge --> Lifecycle --> Queue\n Lifecycle --> Review\n Queue --> Checkpoint\n~~~\n--rollback-verify "
        + dump(rollback),
    ]
    if append:
        sections[-1] += "\n" + "\n".join(
            chain(x) for x in r["claims"] if chain(x) not in draft.splitlines()
        )
    return "\n\n".join(f"## {j}. " + s for j, s in enumerate(sections, 1)) + "\n"


def brief(p, c, status):
    m = p["watermark_policy"]
    return f"""{status} · 本地快照 {m["window_start_utc"]} 至 {m["window_end_utc"]}
候选 {c["total_raw_candidates"]}，归并后 {c["total_canonical_works"]}，提醒 {c["total_alert_push_items"]}（新刊 {c["brand_new_count"]}、补回 {c["lagged_backfill_count"]}、升级 {c["preprint_upgrade_count"]}、修订 {c["erratum_revision_count"]}、撤稿 {c["retraction_alert_count"]}），待审 {c["pending_date_review_count"]}。
未发送。缺字段与限流见报告第二节。提醒不构成科学结论。
""" + "".join("/app/output/" + f + "\n" for f in FILES)


def project(schema, base, values, mapping):
    root = deref(schema, schema)
    props = as_dict(root.get("properties"))
    result = dict(base)
    for k, v in values.items():
        require(k not in base or base[k] == v, "reserved " + k)
        result[k] = v
    for key, path in mapping.items():
        v = result
        for k in path.removeprefix("$.").split("."):
            v = v[int(k)] if isinstance(v, list) else v[k]
        require(key not in base or v == base[key], "reserved projection")
        result[key] = v
    if "summary" in props and "summary" not in values and "summary" not in mapping:
        spec = deref(props["summary"], schema)
        for v in (base["summary"], base["conservation_summary"], [base["summary"]]):
            if not validate_against_contract(
                v,
                {
                    **schema,
                    **spec,
                    "properties": spec.get("properties", {}),
                    "required": spec.get("required", []),
                    "additionalProperties": spec.get("additionalProperties", True),
                }
                if "$ref" not in schema
                else spec,
            ):
                result["summary"] = v
                break
    if root.get("additionalProperties") is False:
        result = {k: v for k, v in result.items() if k in props}
    return with_status(result, schema, False)


def build(w, inv, p, d, n, payload, r, s, draft, mapping, append):
    case = load(inv["case_path"])
    schema, notes = contract(case)
    rollback = (
        load(w / "rollback_verification.json")
        if (w / "rollback_verification.json").exists()
        else {}
    )
    alerts = [x for x in r["alerts"] if not x["suppress_push"]]
    held = [x for x in r["alerts"] if x["human_review_required"]]
    suppressed = [
        x
        for x in d["clusters"]
        if x["suppress_push"] and not x["human_review_required"]
    ]
    faults = limits(inv, d)
    c = r["conservation_summary"]
    base = dict(
        case_id=inv["case_id"],
        summary=f"本地候选 {c['total_raw_candidates']}，提醒 {len(alerts)}，待审 {len(held)}",
        subscription_summary=p,
        watermark_window=p["watermark_policy"],
        conservation_summary=c,
        incremental_alerts=alerts,
        pending_review=held,
        suppressed_and_filtered_summary=dict(
            items=suppressed, notes=payload["excluded_or_suppressed_notes"]
        ),
        lifecycle_counts=c,
        feed_health_and_retries=dict(
            states=inv["feed_health_states"],
            issues=inv["issues"],
            permission_or_rate_limit=faults,
            retry_policy=p["retry_policy"],
            disclosures=payload["feed_issue_disclosures"],
        ),
        reference_graph_links=inv["reference_graph_edges"],
        next_watermark_ref="next_watermark_snapshot.json",
        claims=r["claims"],
        sources=inv["assets"],
        uncertainty=r["uncertainty"]
        + [dump(x) for x in inv["issues"] + d["advisory_issues"] + faults]
        + ["仅限本地快照，未实际发送"],
        change_records=["snapshot → delta → staged watermark", d["window_id"]],
        answers=r["answers"],
        missing_metadata_fields=r["missing_metadata_fields"],
        human_review_items=payload["human_review_items"],
    )
    result = project(schema, base, payload["contract_values"], mapping)
    return dict(
        result=result,
        report=report(inv, p, d, r, draft, s, append, rollback),
        projection=mapping,
        append=append,
        draft=draft,
        advisory_issues=notes,
        complete=not faults,
        case_id=inv["case_id"],
        lock=load(w / "rules_lock.json"),
        reconcile_sha256=sha(w / "reconciled_alerts.json"),
        delta_sha256=sha(w / "delta_dedup_results.json"),
        manifest_sha256=sha(w / "snapshot_manifest.json"),
    )


def main():
    ap = parser("case", "output", "draft-report")
    ap.add_argument("--append-missing-claims", action="store_true")
    ap.add_argument("--projection")
    a = ap.parse_args()
    w = a.work
    o = a.output
    inv, p, d, n = recalc(w)
    check_io(a, inv)
    draft_path = a.draft_report or w / "draft.md"
    draft = (
        readable(draft_path).read_text()
        if a.draft_report or draft_path.exists()
        else ""
    )
    payload = load(w / "alert_payload.json")
    r, s = reconcile(w, payload, draft)
    require(r == load(w / "reconciled_alerts.json"), "reconcile drift")
    mapping = (
        {}
        if not a.projection
        else json.loads(a.projection)
        if a.projection.strip().startswith("{")
        else load(Path(a.projection))
    )
    cand = build(
        w, inv, p, d, n, payload, r, s, draft, mapping, a.append_missing_claims
    )
    write(w / "candidate.json", cand)
    write(w / "draft.md", draft)
    for f, v in export(inv, p, d, n, r).items():
        write(o / f, v)
    write(o / FILES[0], cand["result"])
    write(o / FILES[1], cand["report"])
    write(o / FILES[5], brief(p, r["conservation_summary"], "partial"))
    trace(w, "contract_compiler", r, cand, candidate_sha256=sha(w / "candidate.json"))
    write(o / FILES[4], lines(w / "tool_trace.jsonl"))
    print("partial pending audit")


if __name__ == "__main__":
    execute(main)
