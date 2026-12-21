from watermark_and_query_auditor import *
import inspect


# BEGIN PORTABLE
def norm(s):
    s = unicodedata.normalize("NFKD", normalize(s))
    return re.sub(
        r"[\W_]+", " ", "".join(c for c in s if not unicodedata.combining(c))
    ).strip()


def doi(v):
    m = re.search(RULES["doi"], re.sub(r"\s+", "", scalar(v)).lower())
    if not m:
        return ""
    value = m[0].rstrip(".,;:]}。")
    while value.endswith(")") and value.count(")") > value.count("("):
        value = value[:-1]
    return value


def sanitize_work_raw(raw):
    """Strip private attachments recursively without changing rollback inputs."""
    if isinstance(raw, list):
        return [sanitize_work_raw(x) for x in raw]
    if isinstance(raw, dict):
        private = {"file", "file_paths", "path", "local_path", "attachment", "attachments"}
        return {
            k: sanitize_work_raw(v)
            for k, v in raw.items()
            if k.lower().replace("-", "_") not in private
        }
    return raw


def embedded_arxiv(r):
    # Restrict fallback matching to arXiv identifiers, not arbitrary DOI suffixes.
    links = [r["doi"]]
    for key, value in r["raw"].items():
        if key.lower() in ("url", "ur", "id", "link", "links"):
            for item in many(value):
                if isinstance(item, dict):
                    links.extend(x for x in (item.get("href"), item.get("url"), item.get("id")) if x)
                else:
                    links.append(item)
    for link in links:
        match = re.search(
            r"(?:10\.48550/arxiv\.|oai:arxiv\.org:|(?:^|//)(?:www\.|export\.)?arxiv\.org/(?:abs|pdf|html)/)"
            + RULES["arxiv"] + r"(?![a-z0-9])",
            scalar(link).lower(),
        )
        if match:
            return match


def normalize_work_keys(r):
    raw = r["raw"]
    authors = []
    for a in r["authors"]:
        parts = norm(a.split(",")[0]).split()
        if parts:
            authors.append(
                parts[0] if len(parts) > 1 and len(parts[-1]) <= 2 else parts[-1]
            )
    y = re.search(r"(?:19|20)\d\d", r["published_date"] or r["year"])
    ax = re.search(RULES["arxiv"], r["arxiv_id"].lower()) or embedded_arxiv(r)
    ver = re.search(r"\d+", r["version"])
    keys = dict(
        doi_norm=doi(r["doi"]),
        title_norm=norm(r["title"]),
        arxiv_base_id=ax[1] if ax else "",
        arxiv_version=int((ax and ax[2]) or (ver and ver[0]) or 0),
        pmid_norm=r["pmid"].split("/")[-1].lower().removeprefix("pmid:"),
        pmcid_norm=r["pmcid"].upper(),
        first_author_surname=next(iter(authors), ""),
        surnames=sorted(set(authors)),
        year_int=int(y[0]) if y else None,
    )
    ids = {x for x in many(raw.get("seen_keys")) if isinstance(x, str) and x}
    for k in RULES["keys"][:-1]:
        if keys[k]:
            ids.add(k + ":" + keys[k])
    rel = as_dict(raw.get("relation"))
    for k, vals in {**rel, "update-to": raw.get("update-to")}.items():
        if not re.search(
            "preprint|retract|correct|update-to|version|errat|withdraw", k, re.I
        ):
            continue
        for x in many(vals):
            ref = as_dict(x)
            s = scalar(ref.get("DOI") or ref.get("doi") or ref.get("id") or x)
            base = re.search(RULES["arxiv"], s.lower())
            if doi(s):
                ids.add("doi_norm:" + doi(s))
            if base:
                ids.add("arxiv_base_id:" + base[1])
    keys["strong"] = sorted(ids)
    return keys


RETRACTION_FIELDS = {
    "isretracted", "is_retracted", "retracted", "retraction_alerted",
    "iswithdrawn", "is_withdrawn", "withdrawn",
}
UPDATE_FIELDS = ("pubtypelist", "pubtype", "update_type", "type", "version_state")
RETRACTION_TITLE = r"(?:retraction|retracted|withdrawn)\s*:"
CORRECTION_TITLE = r"(?:erratum|corrigendum|correction)\b"


def version_facts(r):
    fields = RETRACTION_FIELDS.union(UPDATE_FIELDS, (
        "relation", "update-to", "eprint", "arxiv_id", "arxiv", "arxiv_base_id",
        "arxiv_version", "version", "m1", "doi", "do", "doi_norm", "ty", "journal",
        "versions", "comments", "comment",
    ))
    facts = {k: v for k, v in r["raw"].items() if k.lower() in fields}
    if embedded_arxiv(r):
        facts.update({k: v for k, v in r["raw"].items() if k.lower() in ("url", "ur", "id", "link", "links")})
    if re.match(RETRACTION_TITLE, r["title"], re.I) or re.match(CORRECTION_TITLE, r["title"], re.I):
        facts["title"] = r["title"]
    return facts


def flags(r, k):
    raw = {name.lower(): v for name, v in r["raw"].items()}
    info = dump([raw.get(x) for x in UPDATE_FIELDS]).lower()
    info += " " + dump(list(as_dict(raw.get("relation")))).lower()
    info += (
        " " + dump([as_dict(x).get("type") for x in many(raw.get("update-to"))]).lower()
    )
    ret = any(
        str(raw.get(x)).lower() in ("true", "yes", "1", "y")
        for x in RETRACTION_FIELDS
    ) or bool(
        re.search("retract|withdraw", info)
        or re.match(RETRACTION_TITLE, r["title"], re.I)
    )
    corr = bool(
        re.search("erratum|corrigendum|correction|corrected", info)
        or re.match(CORRECTION_TITLE, r["title"], re.I)
    )
    vor = bool(
        k["doi_norm"]
        and (
            r["type"].lower()
            in (
                "article",
                "article-journal",
                "paper-conference",
                "jour",
                "journal-article",
                "proceedings-article",
                "version_of_record",
            )
            or r["journal"]
            or "has-preprint" in info
            or "version_of_record" in info
        )
        and "preprint" not in r["type"].lower()
    )
    pre = not vor and bool(
        k["arxiv_base_id"] or re.search("preprint|posted-content", info)
    )
    return ret, vor, corr, pre


def groups(records, keys):
    parent = list(range(len(records)))
    owners = {}
    collisions = []

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def merge(i, j):
        a, b = root(i), root(j)
        parent[max(a, b)] = min(a, b)

    for i, k in enumerate(keys):
        for token in k["strong"]:
            merge(i, owners.setdefault(token, i))
    dois = defaultdict(set)
    for i, k in enumerate(keys):
        if k["doi_norm"]:
            dois[root(i)].add(k["doi_norm"])
    index = defaultdict(list)
    for i, k in enumerate(keys):
        tokens = set(k["title_norm"].split())
        for j in sorted({v for t in tokens for v in index[t]}):
            a, b = root(i), root(j)
            if a == b:
                continue
            other = keys[j]
            same = k["title_norm"] == other["title_norm"]
            words = set(other["title_norm"].split())
            if (
                not same
                and len(tokens & words) / len(tokens | words) < RULES["jaccard"]
            ):
                continue
            match = set(k["surnames"]) & set(other["surnames"])
            if (
                (dois[a] and dois[b] and dois[a].isdisjoint(dois[b]))
                or not match
                or not k["year_int"]
                or not other["year_int"]
                or abs(k["year_int"] - other["year_int"]) > RULES["year_gap"]
            ):
                if same:
                    collisions.append(
                        [records[i]["raw_record_id"], records[j]["raw_record_id"]]
                    )
                continue
            merge(a, b)
            dois[root(a)] |= dois[max(a, b)]
        for t in tokens:
            index[t].append(i)
    out = defaultdict(list)
    for i in range(len(records)):
        out[root(i)].append(i)
    return list(out.values()), collisions


def compute(inv, p):
    rows = sanitize_work_raw(inv["records"])
    old = sanitize_work_raw(inv["previous_snapshot"])
    records = rows + old
    n = len(rows)
    m = p["watermark_policy"]
    start = m["window_start_utc"]
    end = m["window_end_utc"]
    dt = lambda s: datetime.datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", s.replace("Z", "+00:00")))
    low = dt(start) - datetime.timedelta(days=m["lookback_days"])

    def within(z, back=False):
        if not z:
            return False
        return (low if back else dt(start)) <= dt(z) and (
            dt(z) <= dt(end) if m["boundary_mode"].endswith("]") else dt(z) < dt(end)
        )

    keys = [normalize_work_keys(r) for r in records]
    f = [flags(r, k) for r, k in zip(records, keys)]
    sets, collisions = groups(records, keys)
    works = []
    corrupt = []
    snapshot = []
    window_id = digest([start, end, p["subscription_topic"]])

    def rank(i):
        ret, vor, corr, pre = f[i]
        return (
            0 if ret else 1 if vor else 2 if corr else 3 if pre else 4,
            -keys[i]["arxiv_version"],
            -sum(bool(x) for x in records[i].values()),
            i,
        )

    def label(i):
        r = records[i]
        return r["doi"] or r["arxiv_id"] or r["title"]

    for members in sets:
        batch = sorted((i for i in members if i < n), key=rank)
        prior = [i for i in members if i >= n]
        if not batch:
            snapshot.extend(records[i] for i in prior)
            continue
        lead = batch[0]
        if not keys[lead]["strong"] and not keys[lead]["title_norm"]:
            corrupt.extend(records[i]["raw_record_id"] for i in batch)
            continue
        cw = f"CW{len(works) + 1:03}"
        meta = {
            k: next(
                (
                    rows[i][k]
                    for i in batch
                    if rows[i][k] or rows[i][k] == 0 and k == "citation_count"
                ),
                rows[lead][k],
            )
            for k in (
                "title",
                "doi",
                "arxiv_id",
                "authors",
                "abstract",
                "journal",
                "year",
                "published_date",
                "indexed_date",
                "pmid",
                "pmcid",
                "citation_count",
                "version",
                "type",
            )
        }
        pub, idx = map(utc, (meta["published_date"], meta["indexed_date"]))
        body = normalize(
            " ".join(
                rows[i]["title"]
                + " "
                + rows[i]["abstract"]
                + " "
                + dump(rows[i]["keywords"])
                for i in batch
            )
        )
        relevant, _, hits = boolean(p["boolean_query"], body)
        excluded = [x for x in p["exclusion_terms"] if normalize(x) in body]
        alerted = any(
            records[i]["raw"].get("retraction_alerted") is True for i in prior
        )
        ver = max(keys[i]["arxiv_version"] for i in batch)
        prev = max((keys[i]["arxiv_version"] for i in prior), default=0)
        event_keys = sorted(
            {
                digest(
                    [
                        keys[i]["doi_norm"],
                        records[i]["raw"].get("update-to"),
                        records[i]["title"],
                    ]
                )
                for i in batch
                if f[i][2]
            }
        )
        past_events = {
            e for i in prior for e in many(records[i]["raw"].get("revision_keys"))
        }
        has_vor = any(f[i][1] for i in batch)
        if any(f[i][0] for i in batch) and not alerted:
            cat = 4
        elif (
            prior
            and not alerted
            and has_vor
            and any(f[i][3] for i in prior)
            and not any(f[i][1] for i in prior)
        ):
            cat = 2
        elif prior and not alerted and (ver > prev or set(event_keys) - past_events):
            cat = 3
        elif prior:
            cat = 5
        elif (
            not relevant
            or excluded
            or (idx and not within(idx, True))
            or (pub and dt(pub) > dt(end))
            or (pub and dt(pub) < low and not idx)
        ):
            cat = 6
        elif within(pub) and (within(idx, True) or not meta["indexed_date"]):
            cat = 0
        elif pub and dt(pub) < dt(start) and within(idx, True):
            cat = 1
        else:
            cat = 7
        category = (TAX["categories"] + [TAX["pending"]])[cat]
        ids = sorted({x for i in members for x in keys[i]["strong"]})
        codes = [TAX["reasons"][cat]]
        if len(batch) > 1:
            codes.append("CROSS_SOURCE_MERGE")
        if not inv["previous_snapshot_refs"]:
            codes.append("COLD_START")
        if prior:
            codes.append("SNAPSHOT_MATCH")
        missing = [
            k
            for k in (
                "title",
                "authors",
                "doi",
                "arxiv_id",
                "published_date",
                "indexed_date",
                "abstract",
                "journal",
            )
            if not meta[k]
        ]
        work = dict(
            **meta,
            canonical_work_id=cw,
            alert_id=("A" + cw[2:]) if cat < 5 else "",
            merged_raw_ids=[rows[i]["raw_record_id"] for i in batch],
            source_feeds=[rows[i]["source_asset_id"] for i in batch],
            anchors=[rows[i]["anchor"] for i in batch],
            seen_in_snapshot_ref=[records[i]["anchor"] for i in prior],
            normalized_dedup_key=keys[lead],
            seen_keys=ids,
            lifecycle_category=category,
            reason_codes=codes,
            matched_query_terms=hits,
            excluded_hits=excluded,
            relevance_tier="matched"
            if relevant and not excluded
            else "history"
            if prior
            else "unmatched",
            alert_priority=TAX["priority"][cat],
            suppress_push=cat >= 5,
            human_review_required=cat == 7,
            missing_metadata_fields=missing,
            clock_basis="indexed_date"
            if idx
            else "published_date"
            if pub
            else "unknown",
            published_date_utc=pub,
            indexed_date_utc=idx,
            version_chain_from=label(prior[0]) if prior else "",
            version_chain_to=label(lead),
            retry_idempotency_key=hashlib.sha256(
                (window_id + cw + category).encode()
            ).hexdigest(),
        )
        works.append(work)
        if cat < 5:
            state = (
                "retraction_notice"
                if cat == 4
                else "version_of_record"
                if has_vor
                else "preprint"
                if any(f[i][3] for i in batch)
                else meta["type"]
            )
            snapshot.append(
                dict(
                    **meta,
                    seen_keys=ids,
                    version_state=state,
                    retraction_alerted=cat == 4,
                    revision_keys=sorted(set(event_keys) | past_events),
                    arxiv_version=max(ver, prev),
                    retry_idempotency_key=work["retry_idempotency_key"],
                )
            )
        elif prior:
            snapshot.extend(records[i] for i in prior)
    counts = {
        k: sum(r["lifecycle_category"] == cat for r in works)
        for k, cat in zip(TAX["counts"], TAX["categories"] + [TAX["pending"]])
    }
    counts.update(
        total_raw_candidates=n,
        total_canonical_works=len(works),
        total_alert_push_items=sum(not r["suppress_push"] for r in works),
        within_batch_dedup_merged_count=sum(
            len(r["merged_raw_ids"]) - 1 for r in works
        ),
        corrupt_or_unparseable_count=len(corrupt),
    )
    previous = [x["raw"] if "raw_record_id" in x else x for x in snapshot]
    return dict(
        window_id=window_id,
        plan_sha256=digest(p),
        clusters=works,
        lifecycle_counts=counts,
        corrupt_or_unparseable=corrupt,
        raw_keys=keys[:n],
        advisory_issues=[
            dict(code="title_collision_distinct_works", records=x) for x in collisions
        ],
    ), dict(watermark_window_end=end, works=previous, window_id=window_id)


# END PORTABLE


def portable(inv, p, d, nxt):
    src = (
        Path(__file__)
        .read_text()
        .split("# BEGIN PORTABLE\n")[1]
        .split("# END PORTABLE")[0]
    )
    funcs = "\n".join(
        inspect.getsource(x)
        for x in (
            as_dict,
            as_list,
            scalar,
            many,
            dump,
            digest,
            require,
            normalize,
            utc,
            boolean,
        )
    )
    data = {
        k: inv[k] for k in ("records", "previous_snapshot", "previous_snapshot_refs")
    }
    data = sanitize_work_raw(data)
    return (
        "import re, json, hashlib, datetime, unicodedata\nfrom collections import defaultdict\n"
        + funcs
        + "\n"
        + src
        + "\nRULES,TAX,inv,plan=json.loads("
        + repr(dump([RULES, TAX, data, p]))
        + ")\nd,n=compute(inv,plan)\nrequire(digest([d,n])=="
        + repr(digest([d, nxt]))
        + ', "replay mismatch")\nprint("verified",digest(d),d["lifecycle_counts"]["total_raw_candidates"])\n'
    )


def recalc(w):
    inv, p = verify(w)
    d, nxt = compute(inv, p)
    require(
        d == load(w / "delta_dedup_results.json")
        and nxt == load(w / "next_watermark_snapshot.json"),
        "delta or watermark mismatch",
    )
    return inv, p, d, nxt


def restore_history(root, w, inv, nxt):
    """Replace staged state with raw history in a disposable input, then reparse it."""
    staged = root / "restore"
    write(staged / "case.json", {"case_id": "rollback"})
    original = {}
    for x in inv["assets"]:
        if "snapshot" not in x:
            continue
        rel = safe(x["relpath"])
        require(sha(Path(inv["input"]) / rel) == x["sha256"], "original drift")
        if x["asset_id"] in inv["previous_snapshot_refs"]:
            dest = staged / rel
            write(dest, nxt)
            write(dest, readable(w / x["snapshot"]).read_bytes())
            require(sha(dest) == x["sha256"], "history drift")
            original[rel] = x["asset_id"]
    if not original:
        require(not inv["previous_snapshot"], "unbound history")
        return []
    scratch = root / "work"
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / "scripts/watch_inventory.py"),
            "--input",
            str(staged),
            "--work",
            str(scratch),
            "--output",
            str(root / "out"),
            "--stdlib-only",
        ],
        capture_output=True,
        timeout=60,
    )
    require(proc.returncode == 0, "rollback inventory failed")
    restored = load(scratch / "watch_inventory.json")
    paths = {x["asset_id"]: x["relpath"] for x in restored["assets"]}
    rows = restored["previous_snapshot"]
    for row in rows:
        aid = original[paths[row["source_asset_id"]]]
        row.update(source_asset_id=aid, anchor=aid + ":" + row["raw_record_id"])
    require(rows == inv["previous_snapshot"], "restored history mismatch")
    return rows


def main():
    parser_ = parser()
    parser_.add_argument("--rollback-verify", action="store_true")
    a = parser_.parse_args()
    w = a.work
    if a.rollback_verify:
        inv, p, d, nxt = recalc(w)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            restored = restore_history(root, w, inv, nxt)
            again = compute(dict(inv, previous_snapshot=restored), p)
            require(again == (d, nxt), "rollback divergence")
        result = dict(
            verified=True,
            hash_match_rate=1.0,
            delta_sha256=sha(w / "delta_dedup_results.json"),
            original_sha256=digest(inv["previous_snapshot"]),
        )
        write(w / "rollback_verification.json", result)
        trace(w, "watch_rollback_verify", nxt, result, **result)
        print("rollback verified")
        return
    inv, p = verify(w)
    d, nxt = compute(inv, p)
    write(w / "delta_dedup_results.json", d)
    write(w / "next_watermark_snapshot.json", nxt)
    write(w / "repro_watch_run.py", portable(inv, p, d, nxt))
    trace(w, "delta_dedup_and_lifecycle", p, d)
    print(dump(d["lifecycle_counts"])[:480])


if __name__ == "__main__":
    execute(main)
