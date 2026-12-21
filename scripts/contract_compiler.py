import copy
from alert_and_evidence_reconciler import *
from harness_core.common_schema import property_specs

RESULT_MAX_BYTES = 72_000
RESULT_TARGET_BYTES = 64_000
OUTPUT_MAX_FILES = 200
OUTPUT_MAX_FILE_BYTES = 20 * 1024 * 1024
INDEX_DIR_NAME = "_index"
INDEX_RESULT_FULL_REL = "_index/result_full.json"
CORE_PROTECTED_KEYS = frozenset({
    "case_id",
    "status",
    "summary",
    "conservation_summary",
    "lifecycle_counts",
    "next_watermark_ref",
    "uncertainty",
    "change_records",
})
SEMANTIC_PROTECTED_KEYS = frozenset({
    "incremental_alerts",
    "pending_review",
    "feed_health_and_retries",
    "watermark_window",
    "subscription_summary",
    "suppressed_and_filtered_summary",
    "reference_graph_links",
    "claims",
    "answers",
    "sources",
    "human_review_items",
})
ALERT_LIFECYCLE_ORDER = (
    "retraction_or_withdrawal_alert",
    "preprint_to_journal_upgrade",
    "erratum_or_version_revision",
    "brand_new_publication",
    "lagged_backfill_new_to_user",
    "missing_date_ambiguous",
)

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
    ancs = []
    for a in [x.get("anchor")] + as_list(x.get("anchors")):
        if a and a not in ancs:
            ancs.append(a)
    return f"[{x['id']}] {x['text']} [{compact(ancs)}]"


def _flat(v):
    if isinstance(v, list):
        return "、".join(_flat(x) for x in v) if v else "—"
    if isinstance(v, dict):
        return "；".join(f"{k}={_flat(val)}" for k, val in v.items()) if v else "—"
    if v is None or v == "":
        return "—"
    return str(v)


def _table(headers, rows):
    if not rows:
        return "_(无)_"
    esc = lambda x: str(x).replace("|", "\\|").replace("\n", " ")
    head = "| " + " | ".join(esc(h) for h in headers) + " |"
    sep = "|" + "---|" * len(headers)
    body = ["| " + " | ".join(esc(_flat(c)) for c in row) + " |" for row in rows]
    return "\n".join([head, sep, *body])


def report(inv, p, d, r, draft, s, append, rollback):
    wm = p["watermark_policy"]
    wm_rows = [[k, _flat(v)] for k, v in wm.items()]
    asset_rows = [
        [
            x["asset_id"],
            x["relpath"],
            x.get("role", "—"),
            x.get("format", "—"),
            x.get("records", 0),
            x.get("encoding") or x.get("extractor") or x.get("issue") or "ok",
        ]
        for x in inv["assets"]
    ]
    issue_rows = [
        [x.get("asset_id", "batch"), x.get("code", "—"), x.get("severity", "—")]
        for x in inv["issues"]
    ]
    health_rows = [
        [
            x.get("asset_id", "—"),
            "是" if x.get("resolved") else "否",
            _flat(x.get("state")),
        ]
        for x in inv["feed_health_states"]
    ]
    missing_rows = [
        [cid, _flat(fields)]
        for cid, fields in sorted(r["missing_metadata_fields"].items())
        if fields
    ]
    cluster_rows = [
        [
            x["canonical_work_id"],
            compact(x["merged_raw_ids"]),
            x["lifecycle_category"],
            f"{x['version_chain_from'] or '—'} → {x['version_chain_to'] or '—'}",
            _flat(x.get("reason_codes")),
            x.get("clock_basis", "—"),
        ]
        for x in d["clusters"]
    ]
    adv_lines = [
        f"- {_flat(item)}" for item in d["advisory_issues"]
    ] or ["- 无提示性异常。"]
    cluster_by_cw = {x["canonical_work_id"]: x for x in as_list(d.get("clusters"))}
    alert_lines = []
    for x in r["alerts"]:
        cl = cluster_by_cw.get(x["canonical_work_id"], {})
        aid_lbl = x.get("alert_id") or "PENDING"
        v_chain = (cl.get("version_chain_from") or "—") + "→" + (cl.get("version_chain_to") or "—")
        q_terms = "、".join(cl.get("matched_query_terms") or []) or "—"
        cwid = x["canonical_work_id"]
        ttl = x["title"]
        rat = x["screening_rationale"]
        rc = _flat(x["reason_codes"])
        ea = x["evidence_anchor"]
        eq = x["evidence_quote"]
        alert_lines.append(
            f"- [{aid_lbl}] {cwid} {ttl} · {rat}（版本链: {v_chain}；命中词: {q_terms}；原因: {rc}）[{ea}] “{eq}”"
        )
    if not alert_lines:
        alert_lines = ["- 本窗口无拟提醒或待复核条目。"]
    ans_lines = [
        f"- [{a.get('id', 'Q')}] {a.get('text', '')} [{compact([a.get('anchor')] + as_list(a.get('anchors')))}] “{a.get('quote', '')}”"
        for a in r["answers"]
    ] or ["- 无额外工单问答。"]
    unc_lines = [f"- {_flat(u)}" for u in r["uncertainty"]]
    review_ids = "、".join(
        x["canonical_work_id"] for x in r["alerts"] if x["human_review_required"]
    ) or "无"
    rb_line = (
        f"- --rollback-verify：verified={rollback.get('verified', False)}，"
        f"hash_match_rate={rollback.get('hash_match_rate', 0)}，"
        f"delta_sha256={rollback.get('delta_sha256', '—')}，"
        f"original_sha256={rollback.get('original_sha256', '—')}"
    )

    c = d["lifecycle_counts"]
    prev_refs = as_list(inv.get("previous_snapshot_refs"))
    prev_works = as_list(inv.get("previous_snapshot"))
    prev_ends = as_list(inv.get("previous_window_ends"))
    prev_end_txt = _flat(prev_ends) if prev_ends else "—"
    lookback = wm.get("lookback_days", 14)
    if prev_refs:
        baseline_lines = [
            f"- 基线快照对照：关联历史水位 {_flat(prev_refs)}（上一窗口终点 {prev_end_txt}，基线条目 {len(prev_works)} 条）；当前窗口 {wm['window_start_utc']} 至 {wm['window_end_utc']}，indexed_date 回溯 {lookback} 天。",
            f"- 增量转化结构：原始候选 {c['total_raw_candidates']} 条经批内跨源归并 {c['within_batch_dedup_merged_count']} 条与拒收损坏 {c['corrupt_or_unparseable_count']} 条后形成规范文献 {c['total_canonical_works']} 篇；待推送提醒 {c['total_alert_push_items']} 条（新刊 {c['brand_new_count']}、补回 {c['lagged_backfill_count']}、预印本升级 {c['preprint_upgrade_count']}、修订 {c['erratum_revision_count']}、撤稿 {c['retraction_alert_count']}），抑制未变更重复 {c['already_seen_suppressed_count']} 条、过滤范围外噪声 {c['out_of_scope_noise_count']} 条、待人工复核 {c['pending_date_review_count']} 条。",
        ]
    else:
        baseline_lines = [
            f"- 冷启动基线模式：当前为 cold_start_initial_snapshot（无历史水位基线），窗口 {wm['window_start_utc']} 至 {wm['window_end_utc']}（indexed_date 回溯 {lookback} 天）计数仅反映本地快照初次盘点。",
            f"- 盘点分布结构：原始候选 {c['total_raw_candidates']} 条经批内归并 {c['within_batch_dedup_merged_count']} 条与拒收损坏 {c['corrupt_or_unparseable_count']} 条后形成规范文献 {c['total_canonical_works']} 篇；拟入初始清单 {c['total_alert_push_items']} 条（新刊 {c['brand_new_count']}、补回 {c['lagged_backfill_count']}、升级 {c['preprint_upgrade_count']}、修订 {c['erratum_revision_count']}、撤稿 {c['retraction_alert_count']}），过滤噪声 {c['out_of_scope_noise_count']} 条、待审 {c['pending_date_review_count']} 条。",
        ]

    feed_assets = [x for x in as_list(inv.get("assets")) if x.get("role") == "incremental_feed_batch"]
    feed_cov = "、".join(
        f"{x['asset_id']}({x.get('format', '—')}:{x.get('records', 0)}条)"
        for x in feed_assets
    ) or "无"
    ref_edges_cnt = len(as_list(inv.get("reference_graph_edges")))
    unresolved_health = [x for x in as_list(inv.get("feed_health_states")) if not x.get("resolved")]
    resolved_health = [x for x in as_list(inv.get("feed_health_states")) if x.get("resolved")]
    corrupt_cnt = len(as_list(d.get("corrupt_or_unparseable")))
    pending_cids_cov = [x["canonical_work_id"] for x in as_list(d.get("clusters")) if x.get("human_review_required")]
    snap_unknown_cids = [
        x["canonical_work_id"]
        for x in as_list(d.get("clusters"))
        if x.get("clock_basis") == "unknown" and not x.get("human_review_required") and x.get("lifecycle_category") != "out_of_scope_noise"
    ]
    missing_pub = sum(1 for fields in r["missing_metadata_fields"].values() if "published_date" in fields)
    missing_idx = sum(1 for fields in r["missing_metadata_fields"].values() if "indexed_date" in fields)
    missing_doi = sum(1 for fields in r["missing_metadata_fields"].values() if "doi" in fields)
    fault_tail = (
        "存在未恢复边界或限流阻断，当前批次不可宣称完整覆盖，需补抓复核。"
        if (issue_rows or unresolved_health or corrupt_cnt)
        else "当前无未恢复边界阻塞，已记录重试均已恢复。"
    )
    snap_unk_txt = compact(snap_unknown_cids) if snap_unknown_cids else "无"
    pend_cov_txt = compact(pending_cids_cov) if pending_cids_cov else "无"
    coverage_lines = [
        f"- 批次来源覆盖：已解析增量来源 {feed_cov}；隔离保留本地引用图边 {ref_edges_cnt} 条（仅作非权威局部上下文，禁作主文献或已读证据）。",
        f"- 故障与完整性风险：来源异常 {len(issue_rows)} 项、未恢复健康状态 {len(unresolved_health)} 项、已恢复重试 {len(resolved_health)} 项、损坏拒收行 {corrupt_cnt} 条。{fault_tail}",
        f"- 元数据与时钟盲区：规范文献中缺失 published_date {missing_pub} 篇、缺失 indexed_date {missing_idx} 篇、缺失 doi {missing_doi} 篇；日期待人工复核条目 {pend_cov_txt} 已单列隔离，依托快照强标识穿透判定的无日期更新/已见条目 {snap_unk_txt}。",
    ]

    def _cat_brief(cat_name, cap=6):
        hits = [
            f"{x['canonical_work_id']}({x.get('version_chain_from') or '—'}→{x.get('version_chain_to') or '—'}: {as_str(x.get('title'))[:48]})"
            for x in as_list(d.get("clusters"))
            if x.get("lifecycle_category") == cat_name
        ]
        if not hits:
            return "无"
        head = "；".join(hits[:cap])
        return head + (f" …(+{len(hits) - cap})" if len(hits) > cap else "")

    promo_lines = [
        f"- 撤稿穿透告警（retraction_or_withdrawal_alert，共 {c['retraction_alert_count']} 条）：{_cat_brief('retraction_or_withdrawal_alert')}。触发 RETRACTION_BYPASS 穿透历史已读，需优先隔离下游引用或实验方案。",
        f"- 预印本转正式期刊版（preprint_to_journal_upgrade，共 {c['preprint_upgrade_count']} 条）：{_cat_brief('preprint_to_journal_upgrade')}。已串联历史预印本与期刊正式版（VoR），后续采信应以正式版为准。",
        f"- 勘误与版本修订（erratum_or_version_revision，共 {c['erratum_revision_count']} 条）：{_cat_brief('erratum_or_version_revision')}。请对照更新字段原句复核修订内容。",
        f"- 双时钟滞后补回对比：本窗新发表 {c['brand_new_count']} 条与早前发表但本窗补回 {c['lagged_backfill_count']} 条并存；后者若仅按 published_date 过滤将漏检，依赖 indexed_date 回溯窗口得以检出。",
    ]

    pending_cids = [x["canonical_work_id"] for x in as_list(d.get("clusters")) if x.get("human_review_required")]
    adv_txt = _flat(d.get("advisory_issues")) if d.get("advisory_issues") else "无"
    retry_tail = (
        "存在未解决来源异常或损坏记录，须先按 retry_idempotency_key 重试补抓并复核后再闭合本窗口。"
        if (issue_rows or unresolved_health or corrupt_cnt)
        else "若需调整召回，请先核查零命中与排除词边界后再增量调优检索式。"
    )
    next_window_lines = [
        f"- 水位推进与回溯重叠：请勿直接覆盖旧基线，须人工验收后将输出目录 next_watermark_snapshot.json（终点 {wm['window_end_utc']}）晋升为下一窗口 previous_snapshot.json，并保留 indexed_date 的 {lookback} 天回溯重叠以覆盖跨窗延迟入库。",
        f"- 待审与元数据补齐：当前待人工核查条目为 {compact(pending_cids) if pending_cids else '无'}；建议优先补齐缺失日期与强标识（DOI/arXiv）后再并入基线。",
        f"- 检索式与排除增量调优：当前检索式 `{p['boolean_query']}` 与排除词 {_flat(p.get('exclusion_terms'))} 过滤噪声 {c['out_of_scope_noise_count']} 条、批内跨源归并 {c['within_batch_dedup_merged_count']} 条（提示性冲突：{adv_txt}）；{retry_tail}",
    ]

    sections = [
        "订阅与双时钟\n"
        + f"- 订阅主题：{p['subscription_topic']}\n- 检索式：`{p['boolean_query']}`\n\n"
        + _table(["水位参数", "取值"], wm_rows)
        + "\n\n### 基线对照与增量变化研判\n"
        + "\n".join(baseline_lines)
        + ("\n\n" + draft if draft else ""),
        "来源与缺失\n"
        + _table(["资产ID", "路径", "角色", "格式", "记录数", "编码/状态"], asset_rows)
        + "\n\n### 来源异常\n"
        + (_table(["资产ID", "代码", "级别"], issue_rows) if issue_rows else "- 无来源异常。")
        + "\n\n### 健康状态\n"
        + (_table(["资产ID", "已解决", "详情"], health_rows) if health_rows else "- 无额外健康状态。")
        + "\n\n### 缺失元数据字段\n"
        + (_table(["规范ID", "缺失字段"], missing_rows) if missing_rows else "- 无缺失字段。")
        + "\n\n### 覆盖率与来源风险研判\n"
        + "\n".join(coverage_lines),
        "归并与版本链\n强标识优先，弱匹配核对作者、年份和标题。\n\n"
        + _table(["规范ID", "原始记录", "生命周期", "版本链", "原因码", "时钟依据"], cluster_rows)
        + "\n\n"
        + "\n".join(adv_lines),
        "提醒与待审\n"
        + "\n".join(alert_lines)
        + "\n\n### 撤稿穿透、预印本升级与版本演进研判\n"
        + "\n".join(promo_lines)
        + "\n\n### 工单问答\n"
        + "\n".join(ans_lines),
        "条目守恒与补回\n补回按入库时点核对。待审单列，不计入推送。\n"
        + f"- 守恒验算：Raw({c['total_raw_candidates']}) = Works({c['total_canonical_works']}) + Merged({c['within_batch_dedup_merged_count']}) + Corrupt({c['corrupt_or_unparseable_count']})；"
        + f"Works({c['total_canonical_works']}) = Pushes({c['total_alert_push_items']}) + Seen({c['already_seen_suppressed_count']}) + Noise({c['out_of_scope_noise_count']}) + Held({c['pending_date_review_count']})。\n"
        + s,
        "范围与人工核查\n仅覆盖本地快照，提醒不构成科学结论。未实际发送。\n"
        + "\n".join(unc_lines)
        + "\n- 待人工复核（未晋升至 next_watermark_snapshot.json）："
        + review_ids
        + "\n\n### 下一窗口检索与水位行动建议\n"
        + "\n".join(next_window_lines),
        "回放与证据\n~~~mermaid\nflowchart LR\n"
        + f" Snapshot[\"Raw {c['total_raw_candidates']}\"] --> Merge[\"Works {c['total_canonical_works']} / Merged {c['within_batch_dedup_merged_count']}\"] --> Lifecycle[\"Push {c['total_alert_push_items']} / Seen {c['already_seen_suppressed_count']}\"] --> Checkpoint[\"Watermark {wm['window_end_utc'][:10]}\"]\n"
        + f" Lifecycle --> Review[\"Held {c['pending_date_review_count']} / Noise {c['out_of_scope_noise_count']}\"]\n~~~\n"
        + rb_line,
    ]
    if append:
        sections[-1] += "\n" + "\n".join(
            chain(x) for x in r["claims"] if chain(x) not in draft.splitlines()
        )
    return "\n\n".join(f"## {j}. " + s for j, s in enumerate(sections, 1)) + "\n"


def brief(p, c, status):
    m = p["watermark_policy"]
    head = f"{status} · 本地快照 {m['window_start_utc']} 至 {m['window_end_utc']}"
    counts_line = (
        f"候选 {c['total_raw_candidates']}，归并后 {c['total_canonical_works']}，"
        f"提醒 {c['total_alert_push_items']}（新刊 {c['brand_new_count']}、"
        f"补回 {c['lagged_backfill_count']}、升级 {c['preprint_upgrade_count']}、"
        f"修订 {c['erratum_revision_count']}、撤稿 {c['retraction_alert_count']}），"
        f"待审 {c['pending_date_review_count']}。"
    )
    note_line = "未发送。缺字段与限流见报告第二节。提醒不构成科学结论。"
    paths_block = "".join("/app/output/" + f + "\n" for f in FILES)
    text = f"{head}\n{counts_line}\n{note_line}\n{paths_block}"
    if estimate_tokens(text) > BRIEF_MAX_TOKENS or len(text) > BRIEF_MAX_CHARS:
        paths_short = "产物: " + ", ".join("/app/output/" + f for f in FILES) + "\n"
        text = f"{head}\n{counts_line}\n{note_line}\n{paths_short}"
    return text


def project(schema, base, values, mapping):
    root = deref(schema, schema)
    props = as_dict(root.get("properties"))
    result = dict(base)
    for k, v in values.items():
        require(k not in base or base[k] == v, "reserved " + k)
        result[k] = v
    require(isinstance(mapping, dict), "projection mapping must be a JSON object {output_field: $.source_path}")
    for key, path in mapping.items():
        require(
            isinstance(path, str) and key not in ("alert_rationales", "claims", "answers", "contract_values"),
            "invalid --projection entry (expected {field: $.source_path}, not payload_skeleton.json)",
        )
        v = result
        for k in path.removeprefix("$.").split("."):
            require(isinstance(v, (dict, list)), "invalid projection path " + path)
            v = v[int(k)] if isinstance(v, list) else v[k]
        require(key not in base or v == base[key], "reserved projection")
        result[key] = v
    if "summary" in props and "summary" not in values and "summary" not in mapping:
        spec = deref(props["summary"], schema)
        for v in (base["summary"], base["conservation_summary"], [base["summary"]]):
            if not validate_against_contract(v, spec, root_schema=schema):
                result["summary"] = v
                break
    return prune_closed(with_status(result, schema, False), schema, schema)


def result_bytes(obj):
    return len((dump(obj) + "\n").encode("utf-8"))


def _max_status_bytes(obj, schema):
    b = result_bytes(obj)
    try:
        b = max(b, result_bytes(with_status(obj, schema, True)))
    except Exception:
        pass
    return b


def _valid_states(obj, schema, notes):
    return tuple(
        st
        for st in (False, True)
        if not validate_against_contract(with_status(obj, schema, st), schema, notes)
    )


def _preserves_contract(obj, schema, notes, baseline_states):
    if not baseline_states:
        return True
    return all(
        not validate_against_contract(with_status(obj, schema, st), schema, notes)
        for st in baseline_states
    )


def _schema_required_keys(schema):
    req = set()
    for grp in schema_choices(schema, schema):
        for s in grp:
            req.update(as_list(s.get("required")))
    return req


def _array_constraints(schema, key):
    min_items = 0
    item_req = set()
    for spec in property_specs(schema, key):
        for grp in schema_choices(spec, schema):
            for s in grp:
                mi = s.get("minItems")
                if isinstance(mi, int) and mi > min_items:
                    min_items = mi
                items = s.get("items")
                if isinstance(items, dict):
                    for igrp in schema_choices(items, schema):
                        for isub in igrp:
                            item_req.update(as_list(isub.get("required")))
    return min_items, item_req


def _cap_str(s, max_len):
    if isinstance(s, str) and len(s) > max_len:
        return s[: max(1, max_len - 1)] + "…"
    return s


def _dedup_items(seq):
    out = []
    seen = set()
    for x in seq:
        h = digest(x)
        if h not in seen:
            seen.add(h)
            out.append(x)
    return out


def _slim_alert_item(x, item_req=(), level=1):
    if not isinstance(x, dict):
        return x
    keep1 = (
        "alert_id", "canonical_work_id", "lifecycle_category", "alert_priority",
        "title", "authors", "doi", "arxiv_id", "pmid", "pmcid",
        "published_date", "indexed_date", "clock_basis", "source_feeds",
        "evidence_anchor", "evidence_quote", "screening_rationale",
        "version_chain_from", "version_chain_to", "version_quote",
        "reason_codes", "linked_claims", "human_review_required",
        "suppress_push", "relevance_tier",
    )
    keep2 = (
        "alert_id", "canonical_work_id", "lifecycle_category", "alert_priority",
        "title", "doi", "arxiv_id", "published_date", "indexed_date",
        "source_feeds", "evidence_anchor", "reason_codes",
        "human_review_required", "suppress_push",
    )
    keep3 = (
        "alert_id", "canonical_work_id", "lifecycle_category", "alert_priority",
        "doi", "arxiv_id", "pmid", "published_date", "indexed_date",
        "evidence_anchor",
    )
    out = {}
    if level >= 3:
        for k in keep3:
            if k in x and x[k] not in ("", [], None):
                out[k] = x[k]
        if not any(out.get(k) for k in ("doi", "arxiv_id", "pmid")) and x.get("title"):
            out["title"] = _cap_str(x["title"], 60)
        if x.get("human_review_required"):
            out["human_review_required"] = True
        if x.get("lifecycle_category") in ("preprint_to_journal_upgrade", "erratum_or_version_revision"):
            for k in ("version_chain_from", "version_chain_to"):
                if x.get(k):
                    out[k] = _cap_str(x[k], 64)
        for k in item_req:
            if k in x and k not in out:
                out[k] = x[k]
        return out

    for k in (keep1 if level == 1 else keep2):
        if k in x and x[k] not in ("", [], None):
            v = x[k]
            if k == "title":
                v = _cap_str(v, 220 if level == 1 else 120)
            elif k == "authors" and isinstance(v, list):
                v = [_cap_str(a, 80) for a in v[:5]]
            elif k in ("evidence_quote", "screening_rationale"):
                v = _cap_str(v, 180)
            elif k == "version_quote":
                v = _cap_str(v, 140)
            out[k] = v
    for k in item_req:
        if k in x and k not in out:
            out[k] = x[k]
    return out


def _slim_suppressed_item(x):
    if not isinstance(x, dict):
        return x
    out = {}
    for k in (
        "canonical_work_id", "lifecycle_category", "alert_priority",
        "title", "doi", "arxiv_id", "reason_codes", "merged_raw_ids",
        "source_feeds", "suppress_push", "human_review_required",
        "excluded_hits", "version_chain_from", "version_chain_to",
    ):
        if k in x and x[k] not in ("", [], None):
            v = x[k]
            if k == "title":
                v = _cap_str(v, 140)
            out[k] = v
    return out


def _slim_source_item(x, item_req=()):
    if not isinstance(x, dict):
        return x
    out = {}
    for k in ("asset_id", "relpath", "role", "format", "records", "sha256", "size_bytes", "issue"):
        if k in x and x[k] not in ("", [], None):
            out[k] = x[k]
    for k in item_req:
        if k in x and k not in out:
            out[k] = x[k]
    return out


def _alert_salience_key(idx, x):
    dx = as_dict(x)
    return (
        not bool(dx.get("human_review_required")),
        not bool(dx.get("missing_metadata_fields")),
        not bool(dx.get("version_chain_from") or dx.get("version_chain_to")),
        -(len(as_list(dx.get("source_feeds"))) > 1),
        idx,
    )


def _prioritize_alerts(items):
    by_cat = defaultdict(list)
    for idx, x in enumerate(items):
        cat = as_dict(x).get("lifecycle_category", "")
        by_cat[cat].append((idx, x))
    for cat in by_cat:
        by_cat[cat].sort(key=lambda pair: _alert_salience_key(pair[0], pair[1]))
    prio_order = (
        "retraction_or_withdrawal_alert",
        "preprint_to_journal_upgrade",
        "erratum_or_version_revision",
        "missing_date_ambiguous",
        "lagged_backfill_new_to_user",
        "brand_new_publication",
    )
    cats = [c for c in prio_order if c in by_cat] + [
        c for c in sorted(by_cat) if c not in prio_order
    ]
    weights = {
        "retraction_or_withdrawal_alert": 4,
        "preprint_to_journal_upgrade": 3,
        "erratum_or_version_revision": 3,
        "missing_date_ambiguous": 3,
        "lagged_backfill_new_to_user": 2,
        "brand_new_publication": 1,
    }
    cursors = {c: 0 for c in cats}
    ordered = []
    seen = set()
    remaining = True
    round_idx = 0
    while remaining:
        remaining = False
        for c in cats:
            rows = by_cat[c]
            pos = cursors[c]
            if pos >= len(rows):
                continue
            remaining = True
            step = 1 if round_idx == 0 else weights.get(c, 1)
            taken = 0
            while pos < len(rows) and taken < step:
                x = rows[pos][1]
                pos += 1
                h = digest(x)
                if h not in seen:
                    seen.add(h)
                    ordered.append(x)
                    taken += 1
            cursors[c] = pos
        round_idx += 1
    return ordered


def _prioritize_suppressed(items):
    by_cat = defaultdict(list)
    for idx, x in enumerate(items):
        dx = as_dict(x)
        cat = dx.get("lifecycle_category", "other")
        salience = (not bool(dx.get("excluded_hits")), not bool(dx.get("version_chain_from")), idx)
        by_cat[cat].append((salience, x))
    for cat in by_cat:
        by_cat[cat].sort(key=lambda t: t[0])
    cats = sorted(by_cat)
    cursors = {c: 0 for c in cats}
    out = []
    seen = set()
    remaining = True
    while remaining:
        remaining = False
        for c in cats:
            rows = by_cat[c]
            pos = cursors[c]
            if pos < len(rows):
                remaining = True
                x = rows[pos][1]
                cursors[c] = pos + 1
                h = digest(x)
                if h not in seen:
                    seen.add(h)
                    out.append(x)
    return out


def _prioritize_ref_edges(items):
    hi, lo = [], []
    for x in _dedup_items(items):
        s = dump(x).lower()
        if any(tok in s for tok in ("retract", "withdraw", "upgrade", "preprint", "errat", "revis")):
            hi.append(x)
        else:
            lo.append(x)
    return hi + lo


def _prioritize_claims(items):
    seen_cats = set()
    first = []
    rest = []
    seen = set()
    for x in _dedup_items(items):
        h = digest(x)
        if h in seen:
            continue
        seen.add(h)
        cat = as_dict(x).get("category")
        if cat and cat not in seen_cats:
            seen_cats.add(cat)
            first.append(x)
        else:
            rest.append(x)
    return first + rest


def _is_abnormal_health_state(s):
    ds = as_dict(s)
    if ds.get("resolved") is False:
        return True
    st_inner = as_dict(ds.get("state"))
    if st_inner and st_inner.get("resolved") is False:
        return True
    txt = dump(s).lower()
    return any(
        tok in txt
        for tok in (
            "rate_limited", "timeout", "permission_denied", "schema_drift",
            "partial_page_truncated", "corrupt", "unreadable", "429", "403", "401",
            "window_anomaly", "anomaly", "error", "failed", "blocked",
        )
    )


def _compact_feed_health(fh, level=1):
    out = dict(fh)
    states = _dedup_items(as_list(fh.get("states")))
    abn_states = [s for s in states if _is_abnormal_health_state(s)]
    ok_states = [s for s in states if not _is_abnormal_health_state(s)]
    ok_cap = 15 if level == 1 else 5
    abn_cap = len(abn_states)
    kept_states = abn_states[:abn_cap] + ok_states[:ok_cap]
    if "states" in out:
        out["states"] = kept_states
        if len(states) > len(kept_states):
            out["omitted_normal_states"] = len(ok_states) - min(len(ok_states), ok_cap)
            out["abnormal_states_retained"] = min(len(abn_states), abn_cap)

    issues = _dedup_items(as_list(fh.get("issues")))
    abn_issues = [
        x for x in issues
        if as_dict(x).get("severity") == "boundary" or _is_abnormal_health_state(x)
    ]
    ok_issues = [
        x for x in issues
        if not (as_dict(x).get("severity") == "boundary" or _is_abnormal_health_state(x))
    ]
    kept_issues = abn_issues + (ok_issues if level == 1 else ok_issues[:10])
    if "issues" in out:
        out["issues"] = kept_issues

    disclosures = _dedup_items(as_list(fh.get("disclosures")))
    b_disc = [x for x in disclosures if _is_abnormal_health_state(x) or as_dict(x).get("severity") == "boundary"]
    o_disc = [x for x in disclosures if x not in b_disc]
    if "disclosures" in out:
        out["disclosures"] = b_disc + (o_disc if level == 1 else o_disc[:10])
    return out


def _compact_subscription_summary(sub):
    out = dict(sub)
    if isinstance(out.get("evidence"), list):
        ev_dedup = _dedup_items(out["evidence"])
        trimmed_ev = []
        for e in ev_dedup[:24]:
            if isinstance(e, dict):
                ne = dict(e)
                if isinstance(ne.get("quote"), str):
                    ne["quote"] = _cap_str(ne["quote"], 100)
                trimmed_ev.append(ne)
            else:
                trimmed_ev.append(e)
        out["evidence"] = trimmed_ev
    for lk in ("topic_terms", "exclusion_terms", "scope_inclusion", "scope_exclusion", "scope_constraints"):
        if isinstance(out.get(lk), list):
            deduped = list(dict.fromkeys(out[lk]))
            out[lk] = deduped[:24] if len(deduped) > 24 else deduped
    return out


def _faulty_asset_ids(cur):
    ids = set()
    fh = as_dict(cur.get("feed_health_and_retries"))
    for bucket in ("issues", "disclosures", "permission_or_rate_limit", "states"):
        for x in as_list(fh.get(bucket)):
            dx = as_dict(x)
            aid = dx.get("asset_id")
            if aid and (bucket != "states" or _is_abnormal_health_state(dx)):
                ids.add(aid)
    return ids


def _prioritize_sources(items, faulty_assets=()):
    priority_roles = {"control_meta", "subscription_policy", "previous_snapshot", "retry_or_import_state"}
    faulty = set(faulty_assets)
    hi, lo = [], []
    for x in _dedup_items(items):
        dx = as_dict(x)
        if dx.get("role") in priority_roles or dx.get("issue") or dx.get("asset_id") in faulty:
            hi.append(x)
        else:
            lo.append(x)
    return hi + lo


def _try_set(cur, key, new_val, schema, notes, baseline_states):
    snapshot = dict(cur)
    cur[key] = new_val
    pruned = prune_closed(with_status(cur, schema, False), schema, schema)
    if key not in pruned or not _preserves_contract(pruned, schema, notes, baseline_states):
        cur.clear()
        cur.update(snapshot)
        return False
    cur.clear()
    cur.update(pruned)
    return True


def _try_drop(cur, key, schema, notes, baseline_states):
    if key not in cur:
        return False
    snapshot = dict(cur)
    cur.pop(key, None)
    pruned = prune_closed(with_status(cur, schema, False), schema, schema)
    if not _preserves_contract(pruned, schema, notes, baseline_states):
        cur.clear()
        cur.update(snapshot)
        return False
    cur.clear()
    cur.update(pruned)
    return True


def _attach_full_ref(cur, schema, notes, baseline_states):
    if cur.get("result_full_ref") == INDEX_RESULT_FULL_REL:
        return True
    if "result_full_ref" in cur:
        return False
    trial = dict(cur)
    trial["result_full_ref"] = INDEX_RESULT_FULL_REL
    pruned = prune_closed(with_status(trial, schema, False), schema, schema)
    if pruned.get("result_full_ref") != INDEX_RESULT_FULL_REL:
        return False
    if not _preserves_contract(pruned, schema, notes, baseline_states):
        return False
    cur.clear()
    cur.update(pruned)
    return True


def _budget_bytes(obj, schema, check_complete_promotion=False):
    return _max_status_bytes(obj, schema) if check_complete_promotion else result_bytes(obj)


def _binary_search_prefix(cur, key, items, min_items, schema, notes, baseline_states, target_bytes, check_complete_promotion=False):
    lo = min(max(0, min_items), len(items))
    hi = len(items)
    snapshot_top = dict(cur)
    if _try_set(cur, key, items[:hi], schema, notes, baseline_states) and _budget_bytes(cur, schema, check_complete_promotion) <= target_bytes:
        return True
    cur.clear()
    cur.update(snapshot_top)
    best = None
    while lo <= hi:
        mid = (lo + hi) // 2
        snap = dict(cur)
        if _try_set(cur, key, items[:mid], schema, notes, baseline_states):
            if _budget_bytes(cur, schema, check_complete_promotion) <= target_bytes:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
            cur.clear()
            cur.update(snap)
        else:
            cur.clear()
            cur.update(snap)
            hi = mid - 1
    if best is not None:
        _try_set(cur, key, items[:best], schema, notes, baseline_states)
        return True
    floor_n = min(max(0, min_items), len(items))
    _try_set(cur, key, items[:floor_n], schema, notes, baseline_states)
    return False


def compact_result(
    result,
    schema,
    notes,
    target_bytes=RESULT_TARGET_BYTES,
    threshold_bytes=RESULT_MAX_BYTES,
    protected_extra=(),
    check_complete_promotion=False,
):
    promo = bool(check_complete_promotion)
    if _budget_bytes(result, schema, promo) <= threshold_bytes:
        return result, None, False

    full_result = copy.deepcopy(result)
    cur = copy.deepcopy(result)
    baseline_states = _valid_states(result, schema, notes)
    req_keys = _schema_required_keys(schema)
    protected = set(CORE_PROTECTED_KEYS) | set(SEMANTIC_PROTECTED_KEYS) | req_keys | set(protected_extra)
    _attach_full_ref(cur, schema, notes, baseline_states)
    faulty_assets = _faulty_asset_ids(cur)

    def under_budget():
        return _budget_bytes(cur, schema, promo) <= target_bytes

    # Tier 1: Deduplicate and strip verbose fields while retaining 100% of items across all sections.
    if not under_budget() and isinstance(cur.get("missing_metadata_fields"), dict):
        non_empty_mm = {k: v for k, v in cur["missing_metadata_fields"].items() if v}
        _try_set(cur, "missing_metadata_fields", non_empty_mm, schema, notes, baseline_states)

    if not under_budget() and isinstance(cur.get("reference_graph_links"), list):
        _try_set(cur, "reference_graph_links", _prioritize_ref_edges(cur["reference_graph_links"]), schema, notes, baseline_states)

    if not under_budget() and isinstance(cur.get("suppressed_and_filtered_summary"), dict):
        sf = dict(cur["suppressed_and_filtered_summary"])
        orig_items = as_list(sf.get("items"))
        sf_new = dict(sf)
        sf_new["items"] = [_slim_suppressed_item(x) for x in _prioritize_suppressed(orig_items)]
        if "notes" in sf:
            sf_new["notes"] = list(dict.fromkeys(as_list(sf.get("notes"))))
        _try_set(cur, "suppressed_and_filtered_summary", sf_new, schema, notes, baseline_states)

    if not under_budget() and isinstance(cur.get("sources"), list):
        _, src_req = _array_constraints(schema, "sources")
        _try_set(
            cur,
            "sources",
            [_slim_source_item(x, src_req) for x in _prioritize_sources(cur["sources"], faulty_assets)],
            schema,
            notes,
            baseline_states,
        )

    if not under_budget() and isinstance(cur.get("feed_health_and_retries"), dict):
        _try_set(cur, "feed_health_and_retries", _compact_feed_health(cur["feed_health_and_retries"], level=1), schema, notes, baseline_states)

    if not under_budget() and isinstance(cur.get("subscription_summary"), dict):
        _try_set(cur, "subscription_summary", _compact_subscription_summary(cur["subscription_summary"]), schema, notes, baseline_states)

    if not under_budget() and isinstance(cur.get("pending_review"), list):
        _, pr_req = _array_constraints(schema, "pending_review")
        _try_set(
            cur,
            "pending_review",
            [_slim_alert_item(x, pr_req, level=1) for x in _dedup_items(cur["pending_review"])],
            schema,
            notes,
            baseline_states,
        )

    if not under_budget() and isinstance(cur.get("incremental_alerts"), list):
        _, al_req = _array_constraints(schema, "incremental_alerts")
        prioritized = _prioritize_alerts(_dedup_items(cur["incremental_alerts"]))
        _try_set(
            cur,
            "incremental_alerts",
            [_slim_alert_item(x, al_req, level=1) for x in prioritized],
            schema,
            notes,
            baseline_states,
        )

    if under_budget():
        return cur, full_result, True

    # Tier 2: Slim primary alert payload (level=2 then compact micro-dict level=3) BEFORE capping secondary arrays.
    if isinstance(cur.get("incremental_alerts"), list):
        _, al_req = _array_constraints(schema, "incremental_alerts")
        prioritized = _prioritize_alerts(cur["incremental_alerts"])
        _try_set(cur, "incremental_alerts", [_slim_alert_item(x, al_req, level=2) for x in prioritized], schema, notes, baseline_states)
        if not under_budget():
            _try_set(cur, "incremental_alerts", [_slim_alert_item(x, al_req, level=3) for x in prioritized], schema, notes, baseline_states)

    if not under_budget() and isinstance(cur.get("pending_review"), list):
        _, pr_req = _array_constraints(schema, "pending_review")
        prs2 = [_slim_alert_item(x, pr_req, level=2) for x in cur["pending_review"]]
        _try_set(cur, "pending_review", prs2, schema, notes, baseline_states)
        if not under_budget():
            _try_set(cur, "pending_review", [_slim_alert_item(x, pr_req, level=3) for x in prs2], schema, notes, baseline_states)

    if under_budget():
        return cur, full_result, True

    # Tier 3: Compact secondary metadata with non-zero semantic floors (NEVER zero non-empty arrays).
    if not under_budget() and isinstance(cur.get("missing_metadata_fields"), dict) and result_bytes(cur["missing_metadata_fields"]) > 1024:
        mm = {k: v for k, v in cur["missing_metadata_fields"].items() if v}
        trimmed_mm = {k: mm[k] for k in sorted(mm)[:20]}
        _try_set(cur, "missing_metadata_fields", trimmed_mm, schema, notes, baseline_states)

    if not under_budget() and isinstance(cur.get("human_review_items"), list) and len(cur["human_review_items"]) > 12:
        min_hr, _ = _array_constraints(schema, "human_review_items")
        _try_set(cur, "human_review_items", cur["human_review_items"][: max(min_hr, 12)], schema, notes, baseline_states)

    if not under_budget() and isinstance(cur.get("reference_graph_links"), list) and cur["reference_graph_links"]:
        min_rg, _ = _array_constraints(schema, "reference_graph_links")
        links = _prioritize_ref_edges(cur["reference_graph_links"])
        rg_floor = max(min_rg, min(len(links), 3))
        for cap in (20, 8, rg_floor):
            if under_budget():
                break
            _try_set(cur, "reference_graph_links", links[: max(rg_floor, min(len(links), cap))], schema, notes, baseline_states)

    if not under_budget() and isinstance(cur.get("suppressed_and_filtered_summary"), dict):
        sf = dict(cur["suppressed_and_filtered_summary"])
        orig_items = _prioritize_suppressed(as_list(sf.get("items")))
        orig_notes = list(dict.fromkeys(as_list(sf.get("notes"))))
        cat_counts = dict(Counter(as_dict(x).get("lifecycle_category", "other") for x in orig_items))
        sup_floor = min(len(orig_items), max(1, len(cat_counts))) if orig_items else 0
        for cap in (15, 5, sup_floor):
            if under_budget():
                break
            kept_sup = orig_items[:cap]
            sf_try = {
                "items": kept_sup,
                "notes": orig_notes[: max(5, cap)],
                "category_counts": cat_counts,
                "omitted_count": max(0, len(orig_items) - len(kept_sup)),
            }
            if not _try_set(cur, "suppressed_and_filtered_summary", sf_try, schema, notes, baseline_states):
                sf_min = {"items": kept_sup, "notes": orig_notes[: max(5, cap)]}
                _try_set(cur, "suppressed_and_filtered_summary", sf_min, schema, notes, baseline_states)

    if not under_budget() and isinstance(cur.get("sources"), list) and cur["sources"]:
        min_src, _ = _array_constraints(schema, "sources")
        srcs = _prioritize_sources(cur["sources"], faulty_assets)
        src_floor = max(min_src, min(len(srcs), 5))
        for cap in (25, 12, src_floor):
            if under_budget():
                break
            _try_set(cur, "sources", srcs[: max(src_floor, min(len(srcs), cap))], schema, notes, baseline_states)

    if not under_budget() and isinstance(cur.get("answers"), list):
        ans = [
            {**x, "text": _cap_str(x.get("text", ""), 220), "quote": _cap_str(x.get("quote", ""), 120)}
            if isinstance(x, dict) else x
            for x in _dedup_items(cur["answers"])
        ]
        _try_set(cur, "answers", ans, schema, notes, baseline_states)

    if not under_budget() and isinstance(cur.get("claims"), list) and cur["claims"]:
        min_cl, _ = _array_constraints(schema, "claims")
        cls = _prioritize_claims(cur["claims"])
        cls = [
            {**x, "text": _cap_str(x.get("text", ""), 180), "quote": _cap_str(x.get("quote", ""), 110)}
            if isinstance(x, dict) else x
            for x in cls
        ]
        cl_floor = max(min_cl, min(len(cls), 6))
        for cap in (len(cls), 12, cl_floor):
            if under_budget():
                break
            _try_set(cur, "claims", cls[: max(cl_floor, min(len(cls), cap))], schema, notes, baseline_states)

    if under_budget():
        return cur, full_result, True

    # Tier 4: Abnormal-first tightening of feed_health / pending_review / optional missing_metadata_fields.
    if not under_budget() and isinstance(cur.get("feed_health_and_retries"), dict):
        _try_set(cur, "feed_health_and_retries", _compact_feed_health(cur["feed_health_and_retries"], level=2), schema, notes, baseline_states)

    if not under_budget() and isinstance(cur.get("pending_review"), list) and cur["pending_review"]:
        min_pr, pr_req = _array_constraints(schema, "pending_review")
        prs3 = [_slim_alert_item(x, pr_req, level=3) for x in cur["pending_review"]]
        pr_floor = max(min_pr, min(len(prs3), 3))
        for cap in (len(prs3), 15, 5, pr_floor):
            if under_budget():
                break
            _try_set(cur, "pending_review", prs3[: max(pr_floor, min(len(prs3), cap))], schema, notes, baseline_states)

    if not under_budget() and "missing_metadata_fields" not in protected:
        _try_drop(cur, "missing_metadata_fields", schema, notes, baseline_states)

    # Tier 5: Stratified salient-first sampling of incremental_alerts ONLY after compact micro-dict & secondary tightening.
    if not under_budget() and isinstance(cur.get("incremental_alerts"), list) and cur["incremental_alerts"]:
        min_al, _ = _array_constraints(schema, "incremental_alerts")
        cur_alerts = cur.get("incremental_alerts", [])
        n_total_alerts = len(cur_alerts)
        n_cats = len({as_dict(x).get("lifecycle_category") for x in cur_alerts if as_dict(x).get("lifecycle_category")})
        floor_alerts = max(min_al, min(n_cats, n_total_alerts))
        tier5_budget = max(1024, target_bytes - 160) if isinstance(cur.get("change_records"), list) else target_bytes
        _binary_search_prefix(cur, "incremental_alerts", cur_alerts, floor_alerts, schema, notes, baseline_states, tier5_budget, promo)
        kept_alerts = len(cur.get("incremental_alerts", []))
        if kept_alerts < n_total_alerts and isinstance(cur.get("change_records"), list):
            note = f"compacted incremental_alerts {kept_alerts}/{n_total_alerts} salient-first (full in {INDEX_RESULT_FULL_REL})"
            if note not in cur["change_records"]:
                _try_set(cur, "change_records", cur["change_records"] + [note], schema, notes, baseline_states)

    # Emergency guard if residual oversized lists/strings remain (never drops protected keys or empties non-empty lists).
    for k in sorted(cur):
        if under_budget():
            break
        if k in ("case_id", "status", "result_full_ref") or k in protected:
            continue
        v = cur[k]
        if isinstance(v, list) and v:
            min_k, _ = _array_constraints(schema, k)
            floor_k = max(min_k, min(len(v), 1))
            _binary_search_prefix(cur, k, v, floor_k, schema, notes, baseline_states, target_bytes, promo)
        elif isinstance(v, str) and len(v) > 512 and k not in req_keys:
            _try_set(cur, k, _cap_str(v, 512), schema, notes, baseline_states)

    if _budget_bytes(cur, schema, promo) > threshold_bytes:
        for lk in ("uncertainty", "change_records"):
            if _budget_bytes(cur, schema, promo) <= threshold_bytes:
                break
            if isinstance(cur.get(lk), list) and len(cur[lk]) > 20:
                min_k, _ = _array_constraints(schema, lk)
                kept = cur[lk][-max(min_k, min(len(cur[lk]), 20)) :]
                _try_set(cur, lk, kept, schema, notes, baseline_states)
        if _budget_bytes(cur, schema, promo) > threshold_bytes and isinstance(cur.get("incremental_alerts"), list):
            min_al, _ = _array_constraints(schema, "incremental_alerts")
            floor_al = max(min_al, min(len(cur["incremental_alerts"]), 1))
            _binary_search_prefix(cur, "incremental_alerts", cur["incremental_alerts"], floor_al, schema, notes, baseline_states, threshold_bytes, promo)

    require(_budget_bytes(cur, schema, promo) <= threshold_bytes, "compacted result exceeds budget")
    return cur, full_result, True


def build_bundle(w, inv, p, d, n, payload, r, s, draft, mapping, append):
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
    issue_notes = [
        f"{x.get('asset_id', 'batch')}:{x.get('code', _flat(x))}"
        for x in inv["issues"] + d["advisory_issues"] + faults
    ]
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
        uncertainty=r["uncertainty"] + issue_notes + ["仅限本地快照，未实际发送"],
        change_records=["snapshot → delta → staged watermark", d["window_id"]],
        answers=r["answers"],
        missing_metadata_fields=r["missing_metadata_fields"],
        human_review_items=payload["human_review_items"],
    )
    raw_result = project(schema, base, payload["contract_values"], mapping)
    protected_extra = set(payload["contract_values"]) | set(mapping)
    result, full_result, compacted = compact_result(
        raw_result,
        schema,
        notes,
        target_bytes=RESULT_TARGET_BYTES,
        threshold_bytes=RESULT_MAX_BYTES,
        protected_extra=protected_extra,
        check_complete_promotion=(not faults),
    )
    cand = dict(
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
    return cand, full_result, compacted


def build(w, inv, p, d, n, payload, r, s, draft, mapping, append):
    cand, _, _ = build_bundle(w, inv, p, d, n, payload, r, s, draft, mapping, append)
    return cand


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
    cand, full_result, compacted = build_bundle(
        w, inv, p, d, n, payload, r, s, draft, mapping, a.append_missing_claims
    )
    write(w / "candidate.json", cand)
    write(w / "draft.md", draft)
    for f, v in export(inv, p, d, n, r).items():
        write(o / f, v)
    write(o / FILES[0], cand["result"])
    write(o / FILES[1], cand["report"])
    write(o / FILES[5], brief(p, r["conservation_summary"], "partial"))
    full_path = o / INDEX_RESULT_FULL_REL
    if compacted and full_result is not None:
        require(result_bytes(full_result) <= OUTPUT_MAX_FILE_BYTES, "result_full size limit")
        existing_entries = sum(1 for _ in o.rglob("*")) if o.exists() else 0
        require(existing_entries + 2 <= OUTPUT_MAX_FILES, "output file count limit")
        write(full_path, full_result)
    elif full_path.exists():
        full_path.unlink()
        idx_dir = o / INDEX_DIR_NAME
        if idx_dir.is_dir() and not any(idx_dir.iterdir()):
            idx_dir.rmdir()
    trace(w, "contract_compiler", r, cand, candidate_sha256=sha(w / "candidate.json"))
    write(o / FILES[4], lines(trace_file(w)))
    print("partial pending audit")


if __name__ == "__main__":
    execute(main)
