from delta_dedup_and_lifecycle import *

CATEGORIES = "subscription_and_watermark feed_inventory_and_faults dedup_and_normalization lifecycle_and_alerts conservation_reconciliation boundaries_and_rollback".split()
LABELS = [
    "全新发表|全新|新发表|新刊",
    "滞后补回|滞后入库|补回|滞后",
    "预印本转期刊|预印本升级|升级",
    "版本修订|修订|勘误",
    "撤稿提醒|撤稿",
    "历史抑制|已推送重复|已见重复|抑制",
    "范围外噪声|超窗过滤|范围外|噪声|过滤",
    "待人工复核|人工复核|待复核|待审",
    "候选文献|候选|原始条目|raw candidates",
    "规范文献|规范条数|去重后条数|归并条数|规范|去重后|去重|归并后",
    "增量提醒|增量推送|新增提醒|新增推送|新增|推送|提醒",
    "批内去重合并|批内合并|去重合并|重复合并|同批合并|合并|dedup_merged",
    "损坏|异常条目",
]
KEYS_COUNT = (
    TAX["counts"]
    + "total_raw_candidates total_canonical_works total_alert_push_items within_batch_dedup_merged_count corrupt_or_unparseable_count".split()
)

_EN_MONTHS = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_EXTENDED_WHITELIST = (
    TAX["whitelist"]
    + r"|(?<![a-z0-9])F\d+_[a-f0-9]{7}(?::(?:[RH]\d+|p\d+:l\d+(?:-l?\d+)?))?"
    + r"|https?://[^\s)\]>”\"」]+"
    + r"|(?<!\d)10\.\d{4,}/[a-z0-9._();:/+-]+"
    + r"|(?<!\d)(?P<slash_iso>(?:19|20)\d\d/\d{1,2}/\d{1,2})(?!\d)"
    + rf"|(?P<en_date>(?:(?<![A-Za-z]){_EN_MONTHS}\.?\s+\d{{1,2}},?\s+(?:19|20)\d\d|(?<!\d)\d{{1,2}}\s+{_EN_MONTHS}\.?,?\s+(?:19|20)\d\d))(?!\d)"
    + r"|(?<!\d)(?P<ym>(?:19|20)\d\d[-/年]\d{1,2}月?)(?!\d)"
    + r"|(?<!\d)(?P<yrange>(?:19|20)\d\d\s*[-–—至]\s*(?:19|20)\d{2})(?!\d)"
    + r"|(?<!\d)\d+\s*[-–]?\s*(?:天|日|days?(?![A-Za-z])|小时|hours?(?![A-Za-z]))"
    + r"|(?:lookback(?:_days)?\s*(?:[:=]|为|是)?\s*\d+|retry_count\s*(?:[:=]|为|是)?\s*\d+|(?:status_code|http_status|状态码)\s*(?:[:=]|为|是)?\s*[1-5]\d\d)"
    + r"|(?<![A-Za-z0-9_=])(?:COVID-?19|SARS-CoV-2|RoB\s*2|ROBINS-I|AMSTAR-2|QUADAS-2|[A-Z]{2,6}-\d+[A-Za-z0-9-]*)(?![A-Za-z0-9_])"
)
_MD_HEADING_NUM_RE = re.compile(r"(?m)^[ \t]*#{1,6}[ \t]+\d+(?:\.\d+)*\.?[ \t]+")
_LIST_PREFIX_RE = re.compile(r"(?m)(?:^|(?<=[;；\n]))[ \t]*\d{1,3}(?:\.\d{1,2})?[.)][ \t]+")


def without_quotes(text, quotes):
    cleaned = text
    uniq = sorted({q for q in (quotes or ()) if isinstance(q, str) and q}, key=len, reverse=True)
    for q in uniq:
        cleaned = (
            cleaned.replace("“" + q + "”", " ")
            .replace('"' + q + '"', " ")
            .replace("「" + q + "」", " ")
        )
        qs = q.strip()
        if len(qs) >= 4 and not qs.isdigit():
            pat = (r"(?<!\d)" if qs[0].isdigit() else "") + re.escape(qs) + (r"(?!\d)" if qs[-1].isdigit() else "")
            cleaned = re.sub(pat, " ", cleaned)
    return cleaned


def verify_watch_numbers(s, counts, quotes=(), verified=()):
    s = without_quotes(s, quotes)
    s = _MD_HEADING_NUM_RE.sub(" ", s)
    s = _LIST_PREFIX_RE.sub(" ", s)

    pairs = sorted(
        [(a, k) for k, g in zip(KEYS_COUNT, LABELS) for a in [k] + g.split("|")],
        key=lambda t: -len(t[0]),
    )
    labels = dict(pairs)
    label_union = "|".join(labels)
    label_pattern = (
        "("
        + label_union
        + r")(?:总计数|总计|总数|数量|条数|数|共计|共|有|为|计|[:：=|\s*])*"
    )
    rev_pattern = (
        r"(?:总共|共计|共有|共|合计)?[ \t]*([0-9]+)(?!\d|\.\d)[ \t]*"
        r"(?:篇|条|个|项|份|works?|items?|alerts?|papers?)?[ \t]*"
        + "("
        + label_union
        + r")(?![ \t]*(?:总计数|总计|总数|数量|条数|数|共计|共|有|为|计|[:：=|\s*])*[0-9])"
    )

    def mask(m):
        gd = m.groupdict()
        if gd.get("fraction") and re.search(label_pattern + "$", s[: m.start()], re.I):
            raise ValueError("fractional count " + m[0])
        if gd.get("yrange") and re.search(label_pattern + "$", s[: m.start()], re.I):
            raise ValueError("false count " + m[0])
        if gd.get("iso") or gd.get("zh") or gd.get("en_date"):
            value = m[0]
            if gd.get("zh") and "年" not in value:
                value = "2000年" + value
            require(utc(value), "invalid date " + m[0])
        elif gd.get("slash_iso"):
            parts = [int(x) for x in gd["slash_iso"].split("/")]
            try:
                datetime.date(parts[0], parts[1], parts[2])
            except ValueError as exc:
                raise ValueError("invalid date " + m[0]) from exc
        elif gd.get("ym"):
            nums = re.findall(r"\d+", gd["ym"])
            try:
                datetime.date(int(nums[0]), int(nums[1]), 1)
            except (ValueError, IndexError) as exc:
                raise ValueError("invalid date " + m[0]) from exc
        return "·"

    s = re.sub(_EXTENDED_WHITELIST, mask, s, flags=re.I)

    def sub(m):
        require(int(m[2]) == counts[labels[m[1].lower()]], "false count " + m[0])
        return " "

    def rev_sub(m):
        require(int(m[1]) == counts[labels[m[2].lower()]], "false count " + m[0])
        return " "

    s = re.sub(label_pattern + r"([0-9]+)(?!\d|\.\d)", sub, s, flags=re.I)
    s = re.sub(rev_pattern, rev_sub, s, flags=re.I)
    # A bare year immediately after a count label was already audited as a count.
    s = re.sub(r"(?<![\d.])(?:19|20)\d\d(?!\d|\.\d)", " ", s)
    vset = {str(x).strip() for x in (verified or ()) if str(x).strip()}
    if vset:
        for m in re.finditer(r"\d+(?:\.\d+)?", s):
            require(m[0] in vset, "unverified number " + s[:110])
    else:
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
            check_values(x, c, records, report=report)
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
                "quotes",
            ) and not k.endswith("_quote"):
                if type(v) in (float, int) and (
                    k.endswith("_count")
                    or k.startswith("total_")
                    or k in ("citations", "citation", "score", "percentage")
                ):
                    raise ValueError("unsupported statistic " + k)
                check_values(v, c, records, report=k == "contract_values")


def _extract_anchor_list(item):
    out = []
    a = item.get("anchor")
    if isinstance(a, str) and a.strip():
        out.append(a.strip())
    for extra in as_list(item.get("anchors")):
        if isinstance(extra, str) and extra.strip() and extra.strip() not in out:
            out.append(extra.strip())
    return out


def _extract_quote_list(item):
    out = []
    q = item.get("quote")
    if isinstance(q, str) and q.strip():
        out.append(q)
    for extra in as_list(item.get("quotes")):
        if isinstance(extra, str) and extra.strip() and extra not in out:
            out.append(extra)
    return out


def reconcile_acc(w, payload, draft, acc=None):
    own = acc is None
    if own:
        acc = ErrorAccumulator("reconcile")

    inv, p, d, nxt = recalc(w)
    schema_errs = validate_against_contract(
        payload, load(ROOT / "schemas/alert_payload.schema.json"), return_details=True
    )
    if schema_errs:
        acc.extend_from_schema_errors(schema_errs, prefix_code="PAYLOAD_SCHEMA")
        if own:
            raise ValueError("; ".join(acc.blocking_issues(5)))
        return None, ""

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

    def bind_multi(anchor_list, quote_list, err_label="bad_quote"):
        require(anchor_list and quote_list, err_label + " missing")
        for a in anchor_list:
            require(a in nodes, err_label + " " + str(a))
        for q in quote_list:
            matched = any(quote_in_text(q, nodes[a]["text"]) for a in anchor_list)
            require(matched, err_label + " " + str(anchor_list[0]))
            quotes.append(q)

    def claim(x):
        bind_multi(_extract_anchor_list(x), _extract_quote_list(x), "bad_quote")
        require("\n" not in x["text"] and x["text"].strip(), "claim text")

    rationales = payload["alert_rationales"]
    target = {
        r["canonical_work_id"]: r
        for r in works
        if not r["suppress_push"] or r["human_review_required"]
    }
    if not acc.check(
        Counter(x.get("canonical_work_id") for x in rationales) == Counter(target.keys()),
        "ALERT_COVERAGE",
        "alert coverage mismatch against pushes + pending_review",
        path="$.alert_rationales",
        fix_hint="Cover each push and human_review_required CWxxx once in alert_rationales.",
    ) and own:
        raise ValueError("alert coverage")

    for idx, x in enumerate(rationales):
        cid = x.get("canonical_work_id")
        if cid not in target:
            acc.add("UNKNOWN_WORK", f"Unknown work {cid}", path=f"$.alert_rationales[{idx}]")
            continue
        r = target[cid]
        try:
            a = x["evidence_anchor"]
            extra_ea = [e for e in as_list(x.get("evidence_anchors")) if isinstance(e, str) and e.strip()]
            ea_list = [a] + [e for e in extra_ea if e != a]
            require(all(ea in r["anchors"] for ea in ea_list), "wrong work")
            bind_multi(ea_list, [x["evidence_quote"]], "bad_quote")
            if r["lifecycle_category"] in TAX["categories"][2:5]:
                vq = x.get("version_quote")
                if x.get("version_anchor"):
                    va = x["version_anchor"]
                    require(va in r["anchors"], "version source")
                    bind(va, vq)
                    raw = next(y for y in inv["records"] if y["anchor"] == va)
                    facts = version_facts(raw)
                    require(quote_in_text(vq, dump(facts)), "missing version evidence")
                else:
                    cand_vas = [a] + [u for u in r["anchors"] if u != a]
                    matched_va = None
                    for cand_va in cand_vas:
                        if cand_va in nodes and quote_in_text(vq, nodes[cand_va]["text"]):
                            raw = next(y for y in inv["records"] if y["anchor"] == cand_va)
                            if quote_in_text(vq, dump(version_facts(raw))):
                                matched_va = cand_va
                                break
                    require(matched_va is not None, "bad_quote or missing version evidence at " + str(a))
                    quotes.append(vq)
            check_values(x, c, [r])
            for k in set(x) & set(r):
                require(x[k] == r[k], "work mismatch " + k)
            alerts.append({**x, **r})
        except Exception as exc:
            acc.add(
                "RATIONALE_ERROR",
                str(exc)[:300],
                path=f"$.alert_rationales[{idx}]",
                fix_hint="Check evidence_anchor/evidence_quote/version_quote against delta_dedup_results anchors.",
            )
            if own:
                raise

    claims = payload["claims"]
    if not acc.check(
        set(CATEGORIES) <= {x["category"] for x in claims}
        and len(set(x["id"] for x in claims)) == len(claims),
        "CLAIM_COVERAGE",
        "claims must cover all 6 categories with unique ids",
        path="$.claims",
        fix_hint="Include C01..C06 covering all 6 CATEGORIES with unique IDs.",
    ) and own:
        raise ValueError("claim coverage")

    for idx, x in enumerate(claims):
        try:
            require(re.fullmatch(r"C\d+", x["id"]), "claim id")
            claim(x)
        except Exception as exc:
            acc.add(
                "CLAIM_ERROR",
                str(exc)[:300],
                path=f"$.claims[{idx}]",
                fix_hint="Ensure claim id matches Cxx, text is single-line, and quote matches a valid non-reference anchor.",
            )
            if own:
                raise

    for r in alerts:
        r["linked_claims"] = [
            x["id"]
            for x in claims
            if x["category"] == "lifecycle_and_alerts"
            or bool(set(_extract_anchor_list(x)) & set(r["anchors"]))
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
                try:
                    require(ans, "question coverage " + str(qid))
                    claim(ans)
                except Exception as exc:
                    acc.add(
                        "QUESTION_ERROR",
                        str(exc)[:300],
                        path=f"$.answers[{qid}]",
                        fix_hint=f"Provide grounded answer for question id={qid} with anchor and verbatim quote.",
                    )
                    if own:
                        raise

    for fault in limits(inv, d):
        if not acc.check(
            any(
                fault["code"] in dump(x) and fault["asset_id"] in dump(x)
                for x in payload["feed_issue_disclosures"]
            ),
            "UNDISCLOSED_FAULT",
            "undisclosed " + dump(fault),
            path="$.feed_issue_disclosures",
            fix_hint="Copy all boundary issues and batch corrupt_or_unparseable into feed_issue_disclosures.",
        ) and own:
            raise ValueError("undisclosed " + dump(fault))

    try:
        check_values(payload, c, works)
    except Exception as exc:
        acc.add(
            "PAYLOAD_VALUES_ERROR",
            str(exc)[:300],
            path="$.payload",
            fix_hint="Check counts and metadata fields against machine counts and works.",
        )
        if own:
            raise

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
    verified_nums = {
        str(r[f])
        for r in works
        for f in ("citation_count", "year")
        if r.get(f) not in (None, "") and str(r.get(f)).isdigit()
    }
    work_titles = [r["title"] for r in works if r.get("title") and len(r["title"].strip()) >= 8]
    all_quotes = quotes + work_titles
    for idx, s in enumerate(prose):
        asserted = without_quotes(s, all_quotes)
        try:
            require(not overclaim_scan(asserted), "overclaim")
            if not inv["previous_snapshot_refs"]:
                require(
                    not re.search("相对历史|已去重增量|历史新增", s), "cold start claim"
                )
            verify_watch_numbers(s, c, all_quotes, verified=verified_nums)
        except Exception as exc:
            acc.add(
                "PROSE_AUDIT_ERROR",
                str(exc)[:300],
                path=f"$.prose[{idx}]",
                fix_hint="Fix unverified counts/numbers, invalid dates, cold-start phrases, or overclaims.",
            )
            if own:
                raise

    try:
        require(
            not overclaim_scan(
                [x["screening_rationale"] for x in rationales] + [x["text"] for x in claims]
            ),
            "overclaim",
        )
    except Exception as exc:
        acc.add("OVERCLAIM_ERROR", str(exc)[:300], path="$.claims")
        if own:
            raise

    snippet = "\n".join(f"{k}={c[k]}" for k in KEYS_COUNT) + "\n"
    verify_watch_numbers(snippet, c)
    if acc.has_errors:
        return None, ""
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


def reconcile(w, payload, draft):
    return reconcile_acc(w, payload, draft, acc=None)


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
