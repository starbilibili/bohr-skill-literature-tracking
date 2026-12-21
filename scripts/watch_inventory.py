"""Snapshot assets, then parse only the local copies."""

from common import *

CONTROL, POLICY, HISTORY, FEED, STATE, DOC, NOISE = (
    "control_meta subscription_policy previous_watermark_snapshot incremental_feed_batch retry_or_import_state reference_graph_or_doc noise_asset".split()
)
CAND = "candidates papers records articles items entries studies".split()
FAULTS = r"rate_limited|timeout|schema_drift|partial_page_truncated|permission_denied|(?:\bhttp[_ :-]*)?\b(?:429|403|401)\b"
FAULT_FIELDS = {
    "status", "state", "http_status", "http_code", "status_code", "error", "errors",
    "error_code", "error_message", "rate_limited", "timeout", "schema_drift",
    "partial_page_truncated", "http_429", "permission_denied", "retry_count",
}
NORMAL_STATES = {"recovered", "ok", "published", "success", "complete"}


def fault_codes(value):
    if isinstance(value, list):
        return {code for x in value for code in fault_codes(x)}
    if isinstance(value, dict):
        codes = set()
        for k, v in value.items():
            key = k.lower()
            if key not in FAULT_FIELDS | {"code", "message", "reason", "note"}:
                continue
            if str(v).lower() in ("false", "none", "0", "") or key == "retry_count":
                continue
            if key in ("http_429", "rate_limited", "permission_denied", "timeout",
                       "schema_drift", "partial_page_truncated"):
                codes.add("rate_limited" if key == "http_429" else key)
            codes.update(fault_codes(v))
        return codes
    message = re.sub(r"\bhttp_(?=\d)", "http ", scalar(value).lower())
    message = re.sub(
        r"rate limited|permission denied|schema drift|partial page truncated",
        lambda m: m[0].replace(" ", "_"), message,
    )
    return {
        "rate_limited" if token.endswith("429") else
        "permission_denied" if token.endswith(("401", "403")) else token
        for token in re.findall(FAULTS, message)
    }


def role(rel):
    p = Path(rel.lower())
    if p.name in ("task.md", "case.json"):
        return CONTROL
    if re.search(
        "previous|watermark|already_seen|history|baseline|历史|snapshot_prev", p.stem
    ):
        return HISTORY
    if re.search("policy|subscription|订阅|query_plan", p.stem):
        return POLICY
    if re.search("reference_graph|citation_graph|references", p.stem):
        return DOC
    if p.suffix in (".bib", ".ris"):
        return FEED
    if re.search("import_state|retry|feed_status|health|log$", p.stem):
        return STATE
    if p.suffix in (".json", ".jsonl", ".csv", ".tsv", ".xlsx", ".ndjson", ".xml", ".rss", ".atom"):
        return FEED
    return DOC if p.suffix in (".md", ".txt", ".pdf") else NOISE


def scan(i, exclude):
    stack = [i]
    while stack:
        d = stack.pop()
        try:
            mode = d.stat().st_mode
            if not mode & 0o444 or not mode & 0o111:
                raise PermissionError
            with os.scandir(d) as it:
                children = sorted(it, key=lambda e: e.name)
        except OSError:
            yield dict(
                relpath=d.relative_to(i).as_posix(), issue="directory_unreadable"
            )
            continue
        for e in children:
            p = Path(e.path)
            rel = p.relative_to(i).as_posix()
            a = dict(relpath=rel)
            try:
                a["mode"] = stat.S_IMODE(e.stat(follow_symlinks=False).st_mode)
                if e.is_symlink():
                    a["issue"] = "skipped_symlink"
                    try:
                        a["symlink_escapes_root"] = not p.resolve().is_relative_to(i)
                    except (OSError, RuntimeError):
                        a["symlink_escapes_root"] = True
                elif rel != "." and rel in exclude:
                    a["issue"] = "excluded"
                elif e.is_dir(follow_symlinks=False):
                    a["directory"] = True
                    stack.append(p)
                else:
                    a.update(sha256=sha(p), size_bytes=p.stat().st_size)
            except (OSError, ValueError):
                a["issue"] = "file_unreadable"
            yield a


def latex(s):
    return (
        re.sub(r"""\\['"\x60^~=.](?:\{)?([A-Za-z])\}?""", r"\1", s)
        .replace("{", "")
        .replace("}", "")
    )


def date_value(v):
    if isinstance(v, dict):
        parts = as_list(v.get("date-parts"))
        if parts:
            nums = [n for n in as_list(parts[0]) if n is not None and str(n).strip() != ""]
            if nums:
                return "-".join(str(n).zfill(2) if str(n).strip().isdigit() else str(n).strip() for n in nums)
        if v.get("year"):
            nums = [v.get("year"), v.get("month"), v.get("day")]
            nums = [n for n in nums if n is not None and str(n).strip() != ""]
            if nums:
                return "-".join(str(n).zfill(2) if str(n).strip().isdigit() else str(n).strip() for n in nums)
        v = v.get("date-time") or v.get("date") or v.get("timestamp")
    s = scalar(v).strip()
    if re.fullmatch(r"(?:19|20)\d{6}", s):
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s.replace("/", "-").rstrip("-")


def _reconstruct_inverted_abstract(inv_idx):
    if not isinstance(inv_idx, dict) or not inv_idx:
        return ""
    pos_words = []
    for word, positions in inv_idx.items():
        if not isinstance(word, str):
            continue
        for pos in as_list(positions):
            if isinstance(pos, int) and pos >= 0:
                pos_words.append((pos, word))
    if not pos_words:
        return ""
    pos_words.sort(key=lambda x: x[0])
    return " ".join(w for _, w in pos_words)


def _xml_local(tag):
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _xml_text(el):
    if el is None:
        return ""
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip()


def _parse_xml_feed(text, diag):
    root = ET.fromstring(text)
    rtag = _xml_local(root.tag)
    entries = []
    fmt = "xml"
    if rtag == "feed":
        fmt = "atom"
        entries = [el for el in list(root) if _xml_local(el.tag) == "entry"]
    elif rtag in ("rss", "rdf"):
        fmt = "rss"
        for ch in root.iter():
            if _xml_local(ch.tag) == "item":
                entries.append(ch)
    elif rtag == "pubmedarticleset":
        fmt = "pubmed_xml"
        entries = [el for el in root.iter() if _xml_local(el.tag) == "pubmedarticle"]
    else:
        for ch in root.iter():
            if _xml_local(ch.tag) in ("entry", "item", "record", "article", "work"):
                entries.append(ch)
        if not entries and rtag not in ("records", "works", "items", "articles", "channel"):
            diag.append("schema_drift")
            return [], fmt

    parsed = []
    def _xml_attr(node, attr):
        for ak, av in node.attrib.items():
            if ak.lower() == attr:
                return av
        return ""

    for el in entries:
        parent_of = {ch: par for par in el.iter() for ch in par}
        rec = {}
        authors = []
        links = []
        cats = []
        abstracts = []
        pub_date = ""
        upd_date = ""
        retracted_flag = False
        for sub in el.iter():
            t = _xml_local(sub.tag)
            ptag = _xml_local(parent_of[sub].tag) if sub in parent_of else ""
            txt = _xml_text(sub)
            if t == "articletitle" and txt:
                rec["title"] = txt
            elif t == "title" and ptag not in ("journal", "source", "channel") and not rec.get("title") and txt:
                rec["title"] = txt
            elif t in ("summary", "description", "content", "abstracttext") and txt:
                if txt not in abstracts:
                    abstracts.append(txt)
            elif t == "author":
                nm = ""
                last = ""
                fore = ""
                for c in sub:
                    ct = _xml_local(c.tag)
                    ctxt = _xml_text(c)
                    if ct == "name" and ctxt:
                        nm = ctxt
                    elif ct == "lastname" and ctxt:
                        last = ctxt
                    elif ct in ("forename", "firstname", "initials") and not fore and ctxt:
                        fore = ctxt
                full = nm or (", ".join(filter(None, [last, fore]))) or _xml_text(sub)
                if full and full not in authors:
                    authors.append(full)
            elif t == "creator" and txt and txt not in authors:
                authors.append(txt)
            elif t == "link":
                href = sub.get("href") or txt
                if href:
                    links.append(href)
                    if not rec.get("url") and (sub.get("rel") in (None, "", "alternate")):
                        rec["url"] = href
            elif t == "id" and txt and not rec.get("id"):
                rec["id"] = txt
                links.append(txt)
            elif t in ("doi", "elocationid") and txt and not rec.get("doi"):
                if t == "doi" or _xml_attr(sub, "eidtype").lower() == "doi" or "10." in txt:
                    rec["doi"] = txt
            elif t == "articleid" and txt:
                idt = _xml_attr(sub, "idtype").lower()
                if idt == "doi" and not rec.get("doi"):
                    rec["doi"] = txt
                elif idt == "pubmed" and not rec.get("pmid"):
                    rec["pmid"] = txt
                elif idt == "pmc" and not rec.get("pmcid"):
                    rec["pmcid"] = txt
            elif t == "pmid" and txt and not rec.get("pmid"):
                rec["pmid"] = txt
            elif t == "identifier" and txt:
                low = txt.lower()
                if "10." in low and not rec.get("doi"):
                    rec["doi"] = re.sub(r"^doi:\s*", "", txt, flags=re.I)
                elif "arxiv" in low and not rec.get("arxiv_id"):
                    rec["arxiv_id"] = txt
            elif t in ("journal_ref", "publicationname", "source") and txt and not rec.get("journal"):
                rec["journal"] = txt
            elif t == "journal":
                for c in sub:
                    if _xml_local(c.tag) in ("title", "isoabbreviation") and _xml_text(c) and not rec.get("journal"):
                        rec["journal"] = _xml_text(c)
                        break
            elif t in ("published", "pubdate") and not pub_date:
                if txt and len(list(sub)) == 0:
                    pub_date = txt
                elif len(list(sub)) > 0:
                    yr = _xml_text(next((c for c in sub if _xml_local(c.tag) == "year"), None))
                    mo = _xml_text(next((c for c in sub if _xml_local(c.tag) == "month"), None))
                    dy = _xml_text(next((c for c in sub if _xml_local(c.tag) == "day"), None))
                    if yr and mo and dy:
                        pub_date = f"{yr}-{mo.zfill(2) if mo.isdigit() else mo}-{dy.zfill(2)}"
                    elif txt:
                        pub_date = txt
            elif t in ("updated", "indexed", "daterevised", "datecompleted") and not upd_date and txt:
                if len(list(sub)) == 0:
                    upd_date = txt
                else:
                    yr = _xml_text(next((c for c in sub if _xml_local(c.tag) == "year"), None))
                    mo = _xml_text(next((c for c in sub if _xml_local(c.tag) == "month"), None))
                    dy = _xml_text(next((c for c in sub if _xml_local(c.tag) == "day"), None))
                    if yr and mo and dy:
                        upd_date = f"{yr}-{mo.zfill(2)}-{dy.zfill(2)}"
            elif t == "date" and txt and not pub_date:
                pub_date = txt
            elif t == "category":
                term = sub.get("term") or txt
                if term:
                    cats.append(term)
            elif t in ("publicationtype", "comment", "update_type", "type") and txt:
                cats.append(txt)
                if re.search(r"retract|withdraw", txt, re.I):
                    retracted_flag = True
        if abstracts:
            rec["abstract"] = " ".join(abstracts)
        if authors:
            rec["authors"] = authors
        if links:
            rec["links"] = links
            if not rec.get("url"):
                rec["url"] = links[0]
        if pub_date:
            rec["published_date"] = pub_date
        if upd_date:
            rec["indexed_date"] = upd_date
        if cats:
            rec["keywords"] = cats
            if any(re.search(r"retract|withdraw", c, re.I) for c in cats):
                rec["update_type"] = "retraction"
                retracted_flag = True
            elif any(re.search(r"errat|corrigend|correct", c, re.I) for c in cats):
                rec["update_type"] = "erratum"
        if retracted_flag:
            rec["is_retracted"] = True
        if fmt == "atom" and rec.get("id") and "arxiv.org" in rec["id"].lower() and not rec.get("journal"):
            rec.setdefault("type", "preprint")
        parsed.append(rec)
    return parsed, fmt


def record(raw):
    d = {k.lower().replace("-", "_"): v for k, v in raw.items()}

    def get(*keys):
        return next(
            (d[k] for k in keys if d.get(k) is not None and d[k] != "" and d[k] != []),
            "",
        )

    def val(*keys):
        return scalar(get(*keys))

    authors = get(
        "authors", "author", "au", "a1", "authorstring", "authorships"
    ) or as_dict(d.get("authorlist")).get("author")
    names = []
    for a in many(authors):
        if isinstance(a, dict):
            a = as_dict(a.get("author")) or a
            name = (
                a.get("display_name")
                or a.get("fullName")
                or a.get("name")
                or ", ".join(
                    filter(
                        None,
                        [
                            a.get("family") or a.get("lastName"),
                            a.get("given") or a.get("firstName"),
                        ],
                    )
                )
            )
            if name:
                names.append(str(name))
        else:
            names.extend(
                re.split(
                    r"\s+and\s+|;\s*|,\s*(?=[^,]+ [A-Z]{1,3}(?:,|$))", latex(scalar(a))
                )
            )
    if not names and isinstance(d.get("authors_parsed"), list):
        for ap in d["authors_parsed"]:
            if isinstance(ap, list) and ap:
                names.append(", ".join(str(x).strip() for x in ap[:2] if str(x).strip()))
    title = latex(val("title", "ti", "t1", "display_name", "标题", "题名"))
    abstract = val("abstract", "abstracttext", "ab", "n2", "summary", "description", "摘要")
    if not abstract and isinstance(d.get("abstract_inverted_index"), dict):
        abstract = _reconstruct_inverted_abstract(d["abstract_inverted_index"])
    for key, src in [("title", title), ("abstract", abstract)]:
        if "\n" in src:
            cleaned = "\n".join(
                c["text"] for c in chunks(src, "x") if not c["in_references"]
            )
            if key == "title":
                title = cleaned
            else:
                abstract = cleaned
    ids = as_dict(d.get("ids"))
    return dict(
        title=title,
        authors=names,
        abstract=abstract,
        doi=val("doi", "do", "doi_norm") or scalar(ids.get("doi")),
        arxiv_id=val("arxiv", "arxiv_id", "eprint", "arxiv_base_id"),
        pmid=val("pmid")
        or scalar(ids.get("pmid"))
        or (val("id") if val("source") == "MED" else ""),
        pmcid=val("pmcid") or scalar(ids.get("pmcid")),
        journal=(
            val("container_title", "journal", "journal_ref", "journaltitle", "jo", "jf", "t2", "期刊")
            or scalar(as_dict(as_dict(d.get("primary_location")).get("source")).get("display_name"))
            or scalar(as_dict(d.get("host_venue")).get("display_name"))
        ),
        published_date=date_value(
            get(
                "published_date",
                "firstpublicationdate",
                "published_online",
                "published_print",
                "published",
                "issued",
                "publication_date",
                "da",
                "y1",
                "date",
                "py",
                "出版日期",
            )
            or (as_dict(as_list(d.get("versions"))[0]).get("created") if as_list(d.get("versions")) else "")
        ),
        indexed_date=date_value(
            get(
                "indexed_date",
                "firstindexdate",
                "indexed",
                "imported_at",
                "import_date",
                "date_added",
                "local_import_time",
                "indexed_at",
                "update_date",
                "updated_date",
                "updated",
                "deposited",
                "created_date",
                "created",
                "入库日期",
            )
        ),
        year=val("year", "pubyear", "py", "publication_year"),
        type=val("type", "ty", "version_state"),
        version=(
            val("version", "m1", "arxiv_version")
            or (
                scalar(as_dict(as_list(d.get("versions"))[-1]).get("version"))
                if as_list(d.get("versions"))
                else ""
            )
        ),
        keywords=many(get("keywords", "kw", "keywordlist")),
        citation_count=get(
            "citedbycount", "cited_by_count", "is_referenced_by_count", "citation_count"
        ),
        raw=raw,
    )


def table(rows, issues, strict=True):
    if not rows:
        if strict:
            issues.append("empty_table")
        return []
    head = [s.strip() for s in rows[0]]
    if not set(x.lower() for x in head) & set(
        "title ti doi arxiv_id pmid 标题 题名".split()
    ):
        if strict:
            issues.append("schema_drift")
        return []
    out = []
    for row in rows[1:]:
        if not any(row):
            continue
        if len(row) != len(head):
            issues.append("ragged_rows")
        out.append(dict(zip(head, row)))
    if strict and not out:
        issues.append("empty_table")
    return out


def md_tables(text):
    buf = []
    fence = ""
    for line in text.splitlines() + [""]:
        t = line.strip()
        if t.startswith(("~~~", chr(96) * 3)) and (not fence or fence == t[:3]):
            fence = "" if fence else t[:3]
        if not fence and "|" in t:
            buf.append([x.strip() for x in t.strip("|").split("|")])
        else:
            if len(buf) >= 2 and all(re.fullmatch(":?-{3,}:?", x) for x in buf[1]):
                yield [buf[0]] + buf[2:]
            buf = []


def main():
    p = parser("input", "case", "output", "task")
    p.add_argument("--exclude", nargs="*")
    a = p.parse_args()
    i, w, o = a.input, a.work, a.output
    separate(i, w, o)
    case_path = a.case or i / "case.json"
    task = a.task or i / "task.md"
    require(case_path.is_relative_to(i) and task.is_relative_to(i), "external control")
    case = as_dict(load(case_path))
    cid = case.get("case_id")
    schema, _ = contract(case)
    bootstrap_outputs(
        w,
        o,
        {"case_id": cid, "assets": [{"asset_id": "A000", "path": case_path.name}], "tables": []},
        schema,
        current_step="inventory",
        next_cmd='python3 -B "$S/scripts/skill_runner.py" plan --work "$W" --emit-skeleton',
    )
    exclude = [safe(v) for v in as_list(a.exclude) if v != "."]
    manifest = list(scan(i, exclude))
    assets = []
    rows = []
    history = []
    edges = []
    health = []
    pieces = []
    issues = []
    hist_refs = []
    hist_end = []
    clues = []
    names = Counter(Path(m["relpath"]).name for m in manifest)

    def issue(code):
        issues.append(
            dict(
                asset_id=aid,
                code=code,
                severity="advisory"
                if code in TAX["advisory"] or code in ("excluded", "empty_table")
                else "boundary",
            )
        )

    def add(raw, previous=False):
        if previous and isinstance(raw, str):
            raw = {
                "doi"
                if "10." in raw
                else "arxiv_id"
                if re.search(RULES["arxiv"], raw)
                else "title": raw
            }
        raw = raw if isinstance(raw, dict) else {"_corrupt": raw}
        dest = history if previous else rows
        rid = ("H" if previous else "R") + str(len(dest) + 1).zfill(2)
        for ref in many(raw.get("reference") or raw.get("references")):
            edges.append(dict(source=rid, target=ref, asset_id=aid))
        body = {
            k: v
            for k, v in raw.items()
            if k not in ("reference", "references", "reference_graph")
            and k not in TAX["skip"]
        }
        r = record(body)
        anchor = aid + ":" + rid
        r.update(
            raw_record_id=rid,
            source_asset_id=aid,
            source_feed_type=asset["format"],
            anchor=anchor,
        )
        dest.append(r)
        clean = {
            k: v
            for k, v in body.items()
            if k.lower()
            not in ("title", "abstract", "abstracttext", "ab", "n2", "ti", "t1")
        }
        pieces.append(
            dict(
                asset_id=aid,
                anchor=anchor,
                text=r["title"] + "\n" + r["abstract"] + "\n" + dump(clean),
                in_references=False,
            )
        )

    def state(v):
        for s in many(v):
            status = scalar(as_dict(s).get("status")).lower()
            resolved = as_dict(s).get("resolved") is True or status in NORMAL_STATES
            health.append(dict(asset_id=aid, state=s, resolved=resolved))
            if not resolved:
                for code in sorted(fault_codes(s)):
                    issue(code)

    def visit(v, previous=False, explicit=False):
        if isinstance(v, list):
            for item in v:
                visit(item, previous, True)
            return
        if not isinstance(v, dict):
            if explicit:
                add(v, previous)
            return
        _has_explicit_hist_key = any(
            k in v
            for k in (
                "previous_snapshot",
                "already_seen",
                "seen_works",
                "seen_dois",
                "seen_arxiv_ids",
                "seen_ids",
                "watermark_window_end",
                "previous_window_end",
            )
        )
        _has_window_end_works = (
            ("window_end" in v or "window_end_utc" in v)
            and not any(
                k in v
                for k in (
                    "window_start",
                    "window_start_utc",
                    "message",
                    "resultList",
                    "meta",
                    "cursor",
                    "query",
                )
            )
            and any(
                k in v
                for k in (
                    "works", "items", "records", "papers", "articles", "entries",
                )
            )
        )
        if not previous and (_has_explicit_hist_key or _has_window_end_works):
            if aid not in hist_refs:
                hist_refs.append(aid)
            previous = _has_window_end_works or (
                ("watermark_window_end" in v or "previous_window_end" in v)
                and any(
                    k in v
                    for k in (
                        "works", "items", "records", "papers", "articles",
                        "entries", "already_seen", "seen_works", "previous_snapshot",
                    )
                )
            )
            if not previous and (v.get("window_end") or v.get("window_end_utc")):
                hist_end.append(v.get("window_end") or v.get("window_end_utc"))
        if previous:
            for k in ("window_end", "watermark_window_end", "window_end_utc", "previous_window_end"):
                if v.get(k):
                    hist_end.append(v[k])
        for k in ("feed_status", "import_states", "retry_states", "feed_health_states"):
            if v.get(k):
                state(v[k])
        _bib_rec = any(
            k.lower() in ("title", "doi", "arxiv_id", "pmid", "display_name", "arxiv", "doi_norm", "标题", "ti", "t1")
            for k in v
        )
        _explicit_fault_keys = {
            "http_status", "http_code", "status_code", "error", "errors",
            "error_code", "error_message", "rate_limited", "timeout",
            "schema_drift", "partial_page_truncated", "http_429", "permission_denied",
            "retry_count",
        }
        if any(k.lower() in FAULT_FIELDS for k in v):
            _cand_state = {
                k: val for k, val in v.items()
                if k.lower() in FAULT_FIELDS | {"resolved", "source", "message", "code", "reason"}
                and not (k.lower() == "message" and isinstance(val, (dict, list)))
            }
            if (
                kind == STATE
                or not _bib_rec
                or any(k.lower() in _explicit_fault_keys for k in v)
                or bool(fault_codes(_cand_state))
            ):
                state(_cand_state)
        for k in ("edges", "reference_graph", "reference_graph_edges"):
            for x in many(v.get(k)):
                edges.append(dict(asset_id=aid, edge=x))
        if "message" in v and isinstance(v["message"], (dict, list)):
            asset["format"] = "crossref"
            visit(v["message"], previous, True)
            return
        if "resultList" in v:
            if "result" not in as_dict(v["resultList"]):
                issue("schema_drift")
            asset["format"] = "europepmc"
            visit(as_dict(v["resultList"]).get("result"), previous, True)
            return
        if "meta" in v and isinstance(v.get("results"), list) and asset.get("format") == "json":
            asset["format"] = "openalex"
        if any(
            k.lower()
            in (
                "title",
                "doi",
                "arxiv_id",
                "pmid",
                "display_name",
                "arxiv",
                "doi_norm",
                "标题",
            )
            for k in v
        ):
            add(v, previous)
            return
        found = False
        for k in CAND + [
            "results",
            "data",
            "works",
            "seen",
            "seen_works",
            "seen_ids",
            "seen_titles",
            "seen_dois",
            "seen_arxiv_ids",
            "previous_snapshot",
            "already_seen",
            "published_items",
            "responses",
            "response",
            "publisher",
            "paper",
            "article",
            "record",
            "payload",
            "documents",
            "local_import_states",
        ]:
            if k in v:
                visit(
                    v[k],
                    previous or k.startswith(("seen", "previous", "already")),
                    True,
                )
                found = True
        if (
            not found
            and explicit
            and not set(v)
            & set(
                TAX["skip"]
                + [
                    "status", "feed_status", "import_states", "retry_states",
                    "feed_health_states", "reference_graph", "reference_graph_edges",
                    "edges", "window_end", "watermark_window_end", "previous_window_end",
                ]
            )
        ):
            add(v, previous)

    has_explicit_policy = any(
        not m.get("directory") and role(m["relpath"]) == POLICY
        for m in manifest
    )
    for m in manifest:
        if m.get("directory"):
            continue
        rel = m["relpath"]
        src = i / rel
        ext = src.suffix.lower()
        aid = "F" + str(len(assets) + 1).zfill(3) + "_" + digest(rel)[:7]
        kind = CONTROL if src in (task, case_path) else role(rel)
        if not has_explicit_policy and kind == DOC and ext in (".md", ".txt") and not m.get("issue"):
            try:
                _txt, _ = decode(src.read_bytes())
                _non_ref = "\n".join(c["text"] for c in chunks(_txt, aid) if not c["in_references"])
                if re.search(r"(?:window_start|window_end|lookback|indexed_date|published_date|subscription|订阅|回溯|纳入|排除)", _non_ref, re.I) and (
                    re.search(r"\b(?:AND|OR|NOT)\b", _non_ref)
                    or re.search(r"(?:19|20)\d\d[-/年]\d{1,2}(?:[-/月]\d{1,2}日?)?", _non_ref)
                    or re.search(r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z.]*\s+\d{1,2},?\s+\d{4}\b", _non_ref, re.I)
                ):
                    kind = POLICY
            except OSError:
                pass
        asset = dict(**m, asset_id=aid, role=kind, format=ext.lstrip("."))
        assets.append(asset)
        if m.get("issue"):
            issue(m["issue"])
            continue
        if names[src.name] > 1:
            issue("duplicate_basename")
        path = (
            w / "snapshots/raw" / (aid + "__" + re.sub(r"[^\w.-]", "_", src.name)[:60])
        )
        with atomic(path) as t:
            shutil.copyfile(src, t)
        require(sha(path) == m["sha256"], "snapshot drift")
        asset["snapshot"] = str(path.relative_to(w))
        if kind == NOISE:
            issue("noise_asset")
            continue
        before = len(rows)
        hist_before = len(history)
        health_before = len(health)
        issues_before = len(issues)
        diag = []
        prev = kind == HISTORY
        if prev:
            hist_refs.append(aid)
        try:
            if ext == ".pdf":
                pdf = extract_pdf(path, a.stdlib_only)
                asset["extractor"] = pdf["extractor"]
                if pdf["status"] != "ok":
                    issue(pdf["status"])
                if "partial_glyph_loss" in pdf["issues"]:
                    issue("partial_glyph_loss")
                text = "\n".join("\n".join(ls) for _, ls in pdf["pages"])
            elif ext == ".xlsx":
                text = ""
            else:
                text, asset["encoding"] = decode(path.read_bytes())
            if kind in (CONTROL, POLICY, DOC, STATE, HISTORY):
                if src == case_path:
                    text = dump(
                        {
                            k: v
                            for k, v in case.items()
                            if k not in TAX["skip"] and k not in CAND
                        }
                    )
                parts = list(chunks(text, aid))
                pieces.extend(parts)
                body = "\n".join(x["text"] for x in parts if not x["in_references"])
                if kind in (CONTROL, POLICY):
                    clues.append(body[:240])
                if kind in (CONTROL, POLICY):
                    continue
                if ext == ".md":
                    for line in body.splitlines():
                        if re.search(r"\s(?:->|→)\s", line):
                            edges.append(dict(asset_id=aid, edge=line))
                    if "reference_graph" not in rel:
                        for tab in md_tables(body):
                            for x in table(tab, diag, False):
                                add(x, prev)
            if ext in (".json", ".jsonl", ".ndjson"):
                for line in [text] if ext == ".json" else text.splitlines():
                    if not line.strip():
                        continue
                    try:
                        v = json.loads(line)
                    except ValueError:
                        issue("corrupt_or_unparseable")
                        add(None, prev)
                        continue
                    line_start = len(rows)
                    if kind == DOC:
                        edges.extend(
                            dict(asset_id=aid, edge=x)
                            for x in many(as_dict(v).get("edges") or v)
                        )
                    else:
                        visit(v, prev)
                        if kind == FEED and aid in hist_refs and len(rows) == before:
                            asset["role"] = HISTORY
                    if (
                        kind == FEED
                        and len(rows) == line_start
                        and v != []
                        and not set(as_dict(v))
                        & set(
                            CAND
                            + [
                                "message",
                                "resultList",
                                "results",
                                "data",
                                "works",
                                "edges",
                                "reference_graph",
                                "reference_graph_edges",
                                "feed_status",
                                "import_states",
                                "retry_states",
                                "feed_health_states",
                                "status",
                                "previous_snapshot",
                                "already_seen",
                                "seen_works",
                                "seen_dois",
                                "seen_arxiv_ids",
                                "seen_ids",
                                "seen",
                                "seen_titles",
                                "watermark_window_end",
                                "previous_window_end",
                                "local_import_states",
                            ]
                            + TAX["skip"]
                        )
                    ):
                        issue("schema_drift")
            elif ext in (".xml", ".rss", ".atom"):
                xml_rows, xml_fmt = _parse_xml_feed(text, diag)
                asset["format"] = xml_fmt
                for x in xml_rows:
                    add(x, prev)
            elif ext == ".bib":
                for x in bib_entries(text, diag):
                    add(x, prev)
            elif ext == ".ris":
                if text.strip() and not re.search(r"^TY[ \t]*-", text, re.M):
                    issue("corrupt_or_unparseable")
                    add(None, prev)
                    asset["records"] = len(rows) - before
                    continue
                for x in ris_entries(text):
                    if x.get("N1"):
                        state(
                            {"note": x["N1"], "resolved": "recovered" in dump(x["N1"])}
                        )
                    add(x, prev)
            elif ext in (".csv", ".tsv", ".xlsx"):
                tabs = (
                    xlsx(path)
                    if ext == ".xlsx"
                    else [
                        list(
                            csv.reader(
                                io.StringIO(text),
                                delimiter="," if ext == ".csv" else "\t",
                            )
                        )
                    ]
                )
                for tab in tabs:
                    for x in table(tab, diag):
                        add(x, prev)
            elif kind == STATE:
                state(text)
        except Exception as e:
            issue("corrupt_or_unparseable")
            asset["diagnostic"] = str(e)[:140]
            if kind == FEED:
                add(None)
        if (
            ext == ".bib"
            and text.strip()
            and len(rows) == before
            and not prev
            and not re.search(r"@(?:string|comment|preamble)\b", text, re.I)
        ):
            issue("bib_entry_malformed")
            add(None)
        for code in diag:
            issue(code)
        if kind == FEED and len(rows) == before:
            if len(history) > hist_before or aid in hist_refs:
                asset["role"] = HISTORY
            elif len(health) > health_before and len(issues) == issues_before:
                asset["role"] = STATE
        asset["records"] = len(rows) - before
    if not rows and not any(x["role"] == FEED for x in assets):
        asset = next(x for x in assets if x["relpath"] == str(case_path.relative_to(i)))
        aid = asset["asset_id"]
        for k in CAND:
            if case.get(k):
                visit(case[k])
                break
    write_lines(w / "feed_chunks.json", pieces)
    inv = dict(
        input=str(i),
        output=str(o),
        work=str(w),
        case_path=str(case_path),
        case_id=cid,
        case_sha256=sha(case_path),
        task_sha256=sha(task)
        if task.exists() and task.stat().st_mode & 0o444
        else None,
        chunks_sha256=sha(w / "feed_chunks.json"),
        assets=assets,
        records=rows,
        previous_snapshot=history,
        previous_snapshot_refs=hist_refs,
        previous_window_ends=hist_end,
        feed_health_states=health,
        reference_graph_edges=edges,
        issues=issues,
        exclude=exclude,
    )
    write(w / "watch_inventory.json", inv)
    write(
        w / "snapshot_manifest.json",
        dict(
            files=manifest,
            assets=assets,
            inventory_sha256=sha(w / "watch_inventory.json"),
        ),
    )
    brief = (
        f"case {cid} | candidates {len(rows)} | history {len(history)} {hist_refs}\n"
        + dump(Counter(x["code"] for x in issues))
        + "\nmissing "
        + dump(
            {
                k: sum(not x[k] for x in rows)
                for k in ("doi", "abstract", "published_date", "indexed_date")
            }
        )
        + "\n"
        + "\n".join(clues)[:490]
        + "\n"
        + "\n".join(
            f"{x['asset_id']} {x['relpath']} {x.get('records', '')}" for x in assets
        )
    )
    write(w / "watch_digest.md", brief.encode()[:1900].decode("utf8", "ignore"))
    if not (w / "candidate.json").exists():
        partial_stub = dict(
            case_id=cid,
            sources=assets,
            uncertainty=[dump(x) if isinstance(x, dict) else str(x) for x in issues] + ["screening pending"],
            change_records=["inventory: scanned local feeds"],
            total_raw_candidates=len(rows),
        )
        projected_stub = prune_closed(with_status(partial_stub, schema, False), schema, schema)
        if validate_against_contract(projected_stub, schema):
            bootstrap_outputs(
                w,
                o,
                {"case_id": cid, "assets": [{"asset_id": x["asset_id"], "path": x["relpath"]} for x in assets], "tables": []},
                schema,
                errors=[f"{x.get('asset_id')}:{x.get('code')}" for x in issues],
                current_step="inventory",
                next_cmd='python3 -B "$S/scripts/skill_runner.py" plan --work "$W" --emit-skeleton',
            )
        else:
            write(o / "result.json", projected_stub)
    trace(w, "watch_inventory", manifest, inv)
    print(brief[:370])


if __name__ == "__main__":
    execute(main)
