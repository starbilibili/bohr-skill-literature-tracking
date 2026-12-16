from delta_dedup_and_lifecycle import *

CATEGORIES = "subscription_and_watermark feed_inventory_and_faults dedup_and_normalization lifecycle_and_alerts conservation_reconciliation boundaries_and_rollback".split()
LABELS = [
    "全新发表|全新|新发表|新刊",
    "滞后补回|滞后入库|补回|滞后",
    "升级",
    "修订|勘误",
    "撤稿提醒|撤稿",
    "历史抑制|已推送重复|抑制",
    "噪声|过滤",
    "待复核|待审",
    "候选文献|候选|原始条目|raw candidates",
    "规范文献|规范|去重后|去重|归并后",
    "新增提醒|新增推送|新增|推送|提醒",
    "批内去重合并|去重合并|重复合并|同批合并|合并|dedup_merged",
    "损坏|异常条目",
]
KEYS_COUNT = (
    TAX["counts"]
    + "total_raw_candidates total_canonical_works total_alert_push_items within_batch_dedup_merged_count corrupt_or_unparseable_count".split()
)


def verify_watch_numbers(s, counts, quotes=()):
    for q in quotes:
        if q:
            s = s.replace("“" + q + "”", "").replace('"' + q + '"', "")

    pairs = sorted(
        [(a, k) for k, g in zip(KEYS_COUNT, LABELS) for a in [k] + g.split("|")],
        key=lambda t: -len(t[0]),
    )
    labels = dict(pairs)
    label_pattern = (
        "("
        + "|".join(labels)
        + r")(?:总计数|总计|总数|数量|条数|数|共计|共|有|为|计|[:：=|\s*])*"
    )

    def mask(m):
        # A calendar expression must be real. Use a leap year for month/day alone.
        if m["fraction"] and re.search(label_pattern + "$", s[:m.start()], re.I):
            raise ValueError("fractional count " + m[0])
        if m["iso"] or m["zh"]:
            value = m[0]
            if m["zh"] and "年" not in value:
                value = "2000年" + value
            require(utc(value), "invalid date " + m[0])
        return "·"

    s = re.sub(TAX["whitelist"], mask, s, flags=re.I)

    def sub(m):
        require(int(m[2]) == counts[labels[m[1].lower()]], "false count " + m[0])
        return " "

    s = re.sub(label_pattern + r"([0-9]+)(?!\d|\.\d)", sub, s, flags=re.I)
    # A bare year immediately after a count label was already audited as a count.
    s = re.sub(r"(?<![\d.])(?:19|20)\d\d(?!\d|\.\d)", " ", s)
    require(not re.search(r"\d", s), "unverified number " + s[:110])
    return True


def conservation(inv, d):
    c = d["lifecycle_counts"]
    works = d["clusters"]
    raw = inv["records"]
    merged = [r for x in works for r in x["merged_raw_ids"]]
    require(
        Counter(merged + d["corrupt_or_unparseable"])
        == Counter(x["raw_record_id"] for x in raw),
        "raw coverage",
    )
    for name, k in zip(TAX["categories"] + [TAX["pending"]], TAX["counts"]):
        require(
            c[k] == sum(x["lifecycle_category"] == name for x in works),
            "category mismatch",
        )
    require(
        len(raw)
        == c["total_raw_candidates"]
        == sum(c[k] for k in TAX["counts"])
        + c["within_batch_dedup_merged_count"]
        + c["corrupt_or_unparseable_count"],
        "raw equation",
    )
    require(
        len(works) == c["total_canonical_works"] == sum(c[k] for k in TAX["counts"]),
        "work equation",
    )
    require(
        sum(not x["suppress_push"] for x in works)
        == c["total_alert_push_items"]
        == sum(c[k] for k in TAX["counts"][:5]),
        "alert equation",
    )
    return c


def limits(inv, d):
    return [x for x in inv["issues"] if x["severity"] == "boundary"] + (
        [dict(asset_id="batch", code="corrupt_or_unparseable")]
        if d["corrupt_or_unparseable"]
        else []
    )


REPORT_FIELDS = {"title", "year", "version"}


def check_values(obj, c, records, report=False):
    if isinstance(obj, list):
        for x in obj:
            check_values(x, c, records)
    if isinstance(obj, dict):
        for k, v in obj.items():
            if report and k in REPORT_FIELDS and not isinstance(v, (list, dict)):
                continue
            aliases = dict(zip(TAX["categories"] + [TAX["pending"]], TAX["counts"]))
            aliases.update(
                raw_count="total_raw_candidates",
                candidate_count="total_raw_candidates",
                total_candidates="total_raw_candidates",
                alert_count="total_alert_push_items",
                push_count="total_alert_push_items",
                total_alerts="total_alert_push_items",
                canonical_count="total_canonical_works",
                merged_count="within_batch_dedup_merged_count",
                suppressed_count="already_seen_suppressed_count",
                upgrade_count="preprint_upgrade_count",
                revision_count="erratum_revision_count",
                retraction_count="retraction_alert_count",
                backfill_count="lagged_backfill_count",
            )
            key = aliases.get(k, k)
            if key in c:
                require(type(v) == int and v == c[key], "count mismatch " + k)
            elif k in (
                "doi",
                "authors",
                "year",
                "arxiv_id",
                "published_date",
                "indexed_date",
                "citation_count",
                "abstract",
                "pmid",
                "title",
                "journal",
                "version",
                "pmcid",
                "citedByCount",
            ):
                require(
                    any(
                        x.get("citation_count" if k == "citedByCount" else k) == v
                        for x in records
                    ),
                    "invented_metadata " + k,
                )
            elif k not in (
                "raw_task",
                "sources",
                "uncertainty",
                "quote",
            ) and not k.endswith("_quote"):
                if type(v) in (float, int) and (
                    k.endswith("_count")
                    or k.startswith("total_")
                    or k in ("citations", "citation", "score", "percentage")
                ):
                    raise ValueError("unsupported statistic " + k)
                check_values(v, c, records, report=k == "contract_values")


def reconcile(w, payload, draft):
    inv, p, d, nxt = recalc(w)
    check_schema(payload, "alert_payload")
    nodes = evidence(w)
    c = conservation(inv, d)
    works = d["clusters"]
    alerts = []
    quotes = []

    def bind(a, q):
        require(
            a in nodes and quote_in_text(q, nodes[a]["text"]), "bad_quote " + str(a)
        )
        quotes.append(q)

    def claim(x):
        bind(x["anchor"], x["quote"])
        require("\n" not in x["text"] and x["text"].strip(), "claim text")

    rationales = payload["alert_rationales"]
    target = {
        r["canonical_work_id"]: r
        for r in works
        if not r["suppress_push"] or r["human_review_required"]
    }
    require(
        Counter(x["canonical_work_id"] for x in rationales) == Counter(target.keys()),
        "alert coverage",
    )
    for x in rationales:
        r = target[x["canonical_work_id"]]
        a = x["evidence_anchor"]
        require(a in r["anchors"], "wrong work")
        bind(a, x["evidence_quote"])
        if r["lifecycle_category"] in TAX["categories"][2:5]:
            va = x.get("version_anchor") or a
            require(va in r["anchors"], "version source")
            vq = x.get("version_quote")
            bind(va, vq)
            raw = next(y for y in inv["records"] if y["anchor"] == va)
            facts = version_facts(raw)
            require(quote_in_text(vq, dump(facts)), "missing version evidence")
        check_values(x, c, [r])
        for k in set(x) & set(r):
            require(x[k] == r[k], "work mismatch " + k)
        alerts.append({**x, **r})
    claims = payload["claims"]
    require(
        set(CATEGORIES) <= {x["category"] for x in claims}
        and len(set(x["id"] for x in claims)) == len(claims),
        "claim coverage",
    )
    for x in claims:
        require(re.fullmatch(r"C\d+", x["id"]), "claim id")
        claim(x)
        for anchor in as_list(x.get("anchors")):
            require(anchor in nodes, "unknown claim anchor")
    for r in alerts:
        r["linked_claims"] = [
            x["id"]
            for x in claims
            if x["category"] == "lifecycle_and_alerts" or x["anchor"] in r["anchors"]
        ]
    case = load(inv["case_path"])
    answers = as_list(payload.get("answers"))
    for key, qs in case.items():
        if "question" in key and isinstance(qs, list):
            for j, q in enumerate(qs):
                qid = (
                    as_dict(q).get("id")
                    or as_dict(q).get("question_id")
                    or f"{key}.{j + 1}"
                )
                ans = next((x for x in answers if x.get("id") == qid), None)
                require(ans, "question coverage " + str(qid))
                claim(ans)
    for fault in limits(inv, d):
        require(
            any(
                fault["code"] in dump(x) and fault["asset_id"] in dump(x)
                for x in payload["feed_issue_disclosures"]
            ),
            "undisclosed " + dump(fault),
        )
    check_values(payload, c, works)
    # Keep report prose and nested article data in scope. A schema version is
    # allowed to be a bare dotted number without the article-version prefix.
    values = dict(payload["contract_values"])
    if re.fullmatch(r"\d+(?:\.\d+)*", scalar(values.get("version"))):
        values.pop("version")
    prose = [draft] + [
        s
        for k, v in dict(payload, contract_values=values).items()
        if k not in ("uncertainty", "raw_task", "sources", "feed_issue_disclosures")
        for s in strings(v)
        if not any(
            s == r.get(f)
            for r in works
            for f in (
                "doi",
                "title",
                "published_date",
                "indexed_date",
                "abstract",
                "journal",
                "arxiv_id",
                "year",
                "pmid",
                "pmcid",
                "version",
            )
        )
    ]
    for s in prose:
        asserted = s
        for quoted in quotes:
            asserted = asserted.replace("“" + quoted + "”", "").replace(
                '"' + quoted + '"', ""
            )
        require(not overclaim_scan(asserted), "overclaim")
        if not inv["previous_snapshot_refs"]:
            require(
                not re.search("相对历史|已去重增量|历史新增", s), "cold start claim"
            )
        verify_watch_numbers(s, c, quotes)
    require(
        not overclaim_scan(
            [x["screening_rationale"] for x in rationales] + [x["text"] for x in claims]
        ),
        "overclaim",
    )
    snippet = "\n".join(f"{k}={c[k]}" for k in KEYS_COUNT) + "\n"
    verify_watch_numbers(snippet, c)
    return dict(
        alerts=sorted(
            alerts,
            key=lambda x: (
                [4, 2, 0, 3, 1, 7].index(
                    (TAX["categories"] + [TAX["pending"]]).index(
                        x["lifecycle_category"]
                    )
                ),
                x["canonical_work_id"],
            ),
        ),
        conservation_summary=c,
        claims=claims,
        permission_or_rate_limit=limits(inv, d),
        missing_metadata_fields={
            x["canonical_work_id"]: x["missing_metadata_fields"] for x in works
        },
        delta_sha256=sha(w / "delta_dedup_results.json"),
        payload_sha256=digest(payload),
        plan_sha256=digest(p),
        uncertainty=payload["uncertainty"],
        answers=answers,
    ), snippet


def main():
    a = parser("payload").parse_args()
    w = a.work
    payload = load(a.payload or w / "alert_payload.json")
    draft = readable(w / "draft.md").read_text() if (w / "draft.md").exists() else ""
    r, s = reconcile(w, payload, draft)
    write(w / "alert_payload.json", payload)
    write(w / "reconciled_alerts.json", r)
    write(w / "verified_watch_snippet.md", s)
    trace(w, "alert_and_evidence_reconciler", payload, r)
    print("verified", len(r["alerts"]), "including review")


if __name__ == "__main__":
    execute(main)
