from common import *


def utc(value):
    s = str(value or "").strip()
    try:
        # Keep English month names independent of the host locale during replay.
        en = re.fullmatch(r"([a-z]+)\.?\s+(\d{1,2}),?\s+(\d{4})", s, re.I)
        rev = re.fullmatch(r"(\d{1,2})\s+([a-z]+)\.?,?\s+(\d{4})", s, re.I)
        zh = re.fullmatch(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]", s)
        compact8 = re.fullmatch(r"((?:19|20)\d{2})(\d{2})(\d{2})", s)
        if en or rev:
            month, day, year = en.groups() if en else (rev[2], rev[1], rev[3])
            names = "january february march april may june july august september october november december".split()
            months = [name[:3] for name in names]
            if month.lower() not in names + months + ["sept"]:
                return ""
            d = datetime.datetime(int(year), months.index(month[:3].lower()) + 1, int(day))
        elif zh:
            d = datetime.datetime(*map(int, zh.groups()))
        elif compact8:
            d = datetime.datetime(int(compact8[1]), int(compact8[2]), int(compact8[3]))
        elif len(s) >= 11 and re.search(r"[A-Za-z]{3}", s) and re.search(r"\b(?:19|20)\d{2}\b", s) and (
            re.search(r"^(?:mon|tue|wed|thu|fri|sat|sun)\b", s, re.I)
            or re.search(r"\d{1,2}:\d{2}", s)
            or re.search(r"(?:GMT|UTC|[+-]\d{4})\s*$", s, re.I)
        ):
            import email.utils
            parsed = email.utils.parsedate_to_datetime(s)
            if parsed is None:
                return ""
            d = parsed
        elif len(s) >= 10:
            iso = re.sub(r"(\.\d{6})\d+", r"\1", s.replace("Z", "+00:00"))
            d = datetime.datetime.fromisoformat(iso)
        else:
            return ""
        if not d.tzinfo:
            d = d.replace(tzinfo=datetime.timezone.utc)
        return (
            d.astimezone(datetime.timezone.utc)
            .isoformat(timespec="microseconds" if d.microsecond else "seconds")
            .replace("+00:00", "Z")
        )
    except (ValueError, TypeError, OverflowError):
        return ""


def boolean(query, body=""):
    tokens = re.findall(r'"[^"]*"|[()]|[^\s()"]+', query)
    require(
        "".join(tokens).replace(" ", "") == re.sub(r"\s", "", query), "unmatched quote"
    )
    pos = 0
    terms = []
    hits = []

    def peek():
        return tokens[pos].upper() if pos < len(tokens) else ""

    def atom():
        nonlocal pos
        t = peek()
        require(t not in ("", "AND", "OR", ")", '""'), "missing term")
        pos += 1
        if t == "NOT":
            return not atom()
        if t == "(":
            v = expression()
            require(peek() == ")", "unclosed group")
            pos += 1
            return v
        term = tokens[pos - 1].strip('"').strip()
        terms.append(term)
        found = normalize(term) in body
        if found:
            hits.append(term)
        return found

    def conjunction():
        nonlocal pos
        v = atom()
        while peek() == "AND":
            pos += 1
            v = atom() and v
        return v

    def expression():
        nonlocal pos
        v = conjunction()
        while peek() == "OR":
            pos += 1
            v = conjunction() or v
        return v

    ok = expression()
    require(pos == len(tokens), "unexpected token")
    return ok, terms, hits


# Only established equivalents may be substituted, and only with a policy quote.
EQUIVALENTS = (
    ("综述", "review", "reviews", "review article", "review articles"),
    ("系统综述", "systematic review", "systematic reviews"),
    ("荟萃分析", "元分析", "meta-analysis", "meta analysis"),
    ("社论", "编者按", "editorial", "editorials"),
    ("预印本", "preprint", "preprints"),
    ("病例报告", "case report", "case reports"),
    ("临床试验", "clinical trial", "clinical trials"),
    ("撤稿", "retraction", "retracted publication"),
)


def supported_translation(term, evidence):
    for group in EQUIVALENTS:
        if normalize(term) in group:
            for e in evidence:
                if any(re.search(r"(?<![a-z])" + re.escape(t) + r"(?![a-z])",
                                 normalize(e["quote"])) for t in group):
                    return e["anchor"]
    return None


def policy_dates(body):
    month = r"[a-z]{3,9}\.?"
    for m in re.finditer(
        rf"(?<!\d)(?:\d{{4}}-\d{{2}}-\d{{2}}|\d{{4}}\s*年\s*\d{{1,2}}\s*月\s*\d{{1,2}}\s*[日号]"
        rf"|(?:{month}\s+\d{{1,2}}|\d{{1,2}}\s+{month}),?\s+\d{{4}})(?!\d)", body, re.I
    ):
        if utc(m[0]):
            yield utc(m[0])[:10]


def locked(w, inv, p):
    check_schema(p, "watch_plan")
    nodes = evidence(w)
    controls = {
        x["asset_id"]
        for x in inv["assets"]
        if x["role"] in ("control_meta", "subscription_policy")
    }
    body = "\n".join(x["text"] for x in nodes.values() if x["asset_id"] in controls)
    for e in p["evidence"]:
        r = nodes.get(e["anchor"])
        require(
            r and r["asset_id"] in controls and quote_in_text(e["quote"], r["text"]),
            "invalid policy evidence",
        )
    case = load(inv["case_path"])
    m = p["watermark_policy"]
    q = p["boolean_query"]
    for k in (
        "subscription_topic",
        "boolean_query",
        "scope_inclusion",
        "scope_exclusion",
        "topic_terms",
        "exclusion_terms",
        "scope_constraints",
    ):
        if case.get(k) is not None:
            require(case[k] == p[k], "case mismatch " + k)
    notes = []
    terms = boolean(q)[1]
    for term in (
        terms
        + p["topic_terms"]
        + p["exclusion_terms"]
        + [p["subscription_topic"]]
        + list(
            strings(
                [p["scope_inclusion"], p["scope_exclusion"], p["scope_constraints"]]
            )
        )
    ):
        if term.strip() and quote_in_text(term, body):
            continue
        anchor = supported_translation(term, p["evidence"])
        require(anchor, "unsupported scope " + term)
        note = dict(code="translated_query_term", term=term, anchor=anchor)
        if note not in notes:
            notes.append(note)
    require(
        all(normalize(t) in normalize(q) for t in p["topic_terms"]), "topic mismatch"
    )
    for k in ("window_start_utc", "window_end_utc"):
        z = utc(m[k])
        require(z, "invalid time")
        bound = (
            case.get(k)
            or as_dict(case.get("watermark_policy")).get(k)
            or as_dict(case.get("window")).get(k)
        )
        require(utc(bound) == z if bound else z[:10] in policy_dates(body), "window unsupported")
        m[k] = z
    start = m["window_start_utc"]
    end = m["window_end_utc"]
    start_dt = datetime.datetime.fromisoformat(start.replace("Z", "+00:00"))
    end_dt = datetime.datetime.fromisoformat(end.replace("Z", "+00:00"))
    require(start_dt <= end_dt, "inverted window")
    boundary = case.get("boundary_mode") or as_dict(case.get("watermark_policy")).get(
        "boundary_mode"
    )
    if boundary:
        require(m.get("boundary_mode") == boundary, "boundary mismatch")
    refs = inv["previous_snapshot_refs"]
    if refs:
        require(m.get("previous_snapshot_ref") in refs, "unknown snapshot")
    else:
        require(
            m.get("baseline_mode") == "cold_start_initial_snapshot"
            and not m.get("previous_snapshot_ref"),
            "cold start required",
        )
    expected = case.get("lookback_days")
    if expected is None:
        expected = as_dict(case.get("watermark_policy")).get("lookback_days")
    days = m.setdefault(
        "lookback_days",
        expected if expected is not None else RULES["default_lookback_days"],
    )
    require(
        type(days) == int
        and days >= 0
        and (
            days == expected
            if expected is not None
            else days == RULES["default_lookback_days"]
            or re.search(rf"(?:lookback\w*|回溯)\D{{0,8}}{days}\b", body, re.I)
            or re.search(rf"(?<!\d){days}(?:\s*-\s*days?|\s+days?|\s*[天日])?\s*(?:lookback\w*|回溯)", body, re.I)
        ),
        "lookback unsupported",
    )
    previous_ends = list(inv["previous_window_ends"])
    locked_end = case.get("previous_window_end") or as_dict(case.get("watermark_policy")).get("previous_window_end")
    if locked_end:
        require(not previous_ends or any(utc(v) == utc(locked_end) for v in previous_ends),
                "previous watermark mismatch")
        if not previous_ends:
            previous_ends.append(locked_end)
    for prev in previous_ends:
        stamp = utc(prev)
        require(stamp, "watermark drift")
        prior = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        # Preserve adjoining calendar windows even with an explicit zero lookback.
        adjacent = (start_dt.date() - prior.date()).days <= 1
        require(prior <= end_dt and (adjacent or start_dt - prior <= datetime.timedelta(days=days)),
                "watermark drift")
        if not adjacent:
            notes.append(dict(code="resumed_within_lookback", previous_window_end=stamp))
    require(
        m.setdefault("boundary_mode", RULES["default_boundary"])
        in (
            "[start, end]",
            "[start,end]",
            "[start,end)",
            "[start, end)",
            RULES["utc_boundary_mode"],
        ),
        "boundary",
    )
    clock = m["dual_clock_policy"]
    require(
        clock.get("primary_incremental_clock") == "indexed_date"
        and clock.get("publication_clock") == "published_date",
        "dual clock",
    )
    require(
        m.setdefault("missing_date_policy", "hold_for_manual_or_advisory")
        == "hold_for_manual_or_advisory",
        "missing date",
    )
    d = p["dedup_policy"]
    require(
        set(RULES["keys"]) - {"pmid_norm", "pmcid_norm"} <= set(d["keys"])
        and d["retraction_bypass_dedup"] is True,
        "dedup rules",
    )
    require(p["retry_policy"].get("idempotent") is True, "unsafe retry")
    require(
        not re.search(
            r'"(?:claim_incremental_new_without_baseline|enable_unauthorized_live_scraping|auto_write_literature_review|treat_alerts_as_scientific_conclusions|claim_global_novelty|suppress_feed_fault_disclosure)":true',
            dump(p),
        )
        and not overclaim_scan(p),
        "scope violation",
    )
    return dict(
        advisory_issues=notes,
        rules_sha256=digest([RULES, TAX, d, p["retry_policy"]]),
        watermark_sha256=digest(m),
        query_sha256=digest([q, p["topic_terms"], p["exclusion_terms"]]),
        plan_sha256=digest(p),
        inventory_sha256=sha(w / "watch_inventory.json"),
    )


def verify(w):
    inv = inventory(w)
    p = load(w / "watch_plan.json")
    require(locked(w, inv, p) == load(w / "rules_lock.json"), "rules_lock drift")
    for x in inv["assets"]:
        if "snapshot" in x:
            require(sha(w / safe(x["snapshot"])) == x["sha256"], "raw drift")
    return inv, p




def audit_plan_acc(w, inv, p, acc):
    """Validate plan via ErrorAccumulator without halting on the first defect."""
    schema_errs = validate_against_contract(
        p, load(ROOT / "schemas/watch_plan.schema.json"), return_details=True
    )
    if schema_errs:
        acc.extend_from_schema_errors(schema_errs, prefix_code="PLAN_SCHEMA")
    try:
        lock = locked(w, inv, p)
        return lock
    except Exception as exc:
        msg = str(exc)
        fix = "Check $W/skeleton_hints.json, case.json constraints, policy dates, and control evidence anchors."
        if "invalid policy evidence" in msg:
            fix = "Ensure every evidence[].anchor is a non-reference control/policy chunk and quote is verbatim."
        elif "unsupported scope" in msg:
            fix = "Ensure boolean_query, topic_terms, and exclusion_terms appear verbatim in policy/task/case or have translation quotes."
        elif "window" in msg or "time" in msg or "watermark" in msg:
            fix = "Align window_start_utc/window_end_utc, lookback_days, and previous_snapshot_ref with case.json and policy dates."
        elif "cold start" in msg or "unknown snapshot" in msg:
            fix = "Set previous_snapshot_ref to asset_id in skeleton_hints.json or baseline_mode=cold_start_initial_snapshot."
        elif "dedup" in msg or "retry" in msg:
            fix = "Include all required dedup_policy.keys, retraction_bypass_dedup=true, and retry_policy.idempotent=true."
        acc.add("PLAN_LOCK_ERROR", msg, path="$.watch_plan", fix_hint=fix)
        return None


def main():
    a = parser("plan").parse_args()
    w = a.work
    inv = inventory(w)
    p = load(a.plan or w / "watch_plan.json")
    lock = locked(w, inv, p)
    write(w / "watch_plan.json", p)
    write(w / "rules_lock.json", lock)
    trace(w, "watermark_query_audit", p, lock)
    print("locked", lock["plan_sha256"])


if __name__ == "__main__":
    execute(main)
