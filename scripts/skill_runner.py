#!/usr/bin/env python3
"Single-entry stateless Card A runner for S15 Literature Discovery & Tracking."

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True
SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from common import (
    BRIEF_MAX_TOKENS,
    HARD_MAX_CHARS,
    ROOT,
    RULES,
    TAX,
    ErrorAccumulator,
    as_dict,
    as_list,
    bootstrap_outputs,
    chunks_file,
    contract,
    deref,
    dump,
    estimate_tokens,
    evidence,
    has_placeholder_guard,
    inventory,
    lines,
    load,
    many,
    now,
    overclaim_guard,
    paginate_items,
    quote_in_text,
    scalar,
    sha,
    separate,
    trace,
    truncate_text_bounded,
    write,
)
from watermark_and_query_auditor import audit_plan_acc, boolean, policy_dates, utc
from delta_dedup_and_lifecycle import version_facts
from alert_and_evidence_reconciler import (
    CATEGORIES,
    limits,
    reconcile_acc,
)
from harness_core.skill_runner import STEPS, StateManager, normalize_step_name

ENV = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
ENTRY = "python3 -B \"$S/scripts/skill_runner.py\""


def entry_cmd(subcmd, extra=""):
    tail = f" {extra}" if extra else ""
    return f"{ENTRY} {subcmd} --work \"$W\"{tail}"


def _resolve_context(args):
    w_raw = getattr(args, "work", None) or os.environ.get("WORK_DIR") or "/app/work"
    w = Path(w_raw).resolve()
    mgr = StateManager(w)
    saved = mgr.load() if mgr.exists() else {}
    paths = saved.get("paths") or {}

    in_raw = getattr(args, "input", None) or paths.get("input") or os.environ.get("INPUT_DIR") or "/input"
    out_raw = getattr(args, "output", None) or paths.get("output") or os.environ.get("OUTPUT_DIR") or "/app/output"
    i = Path(in_raw).resolve()
    o = Path(out_raw).resolve()
    separate(w, i, o)

    raw_case_arg = getattr(args, "case", None)
    if isinstance(raw_case_arg, bool):
        raw_case_arg = getattr(args, "case_file", None)
    case_raw = raw_case_arg or paths.get("case")
    case_path = Path(case_raw).resolve() if case_raw else (i / "case.json")
    raw_task_arg = getattr(args, "task", None)
    if isinstance(raw_task_arg, bool):
        raw_task_arg = getattr(args, "task_file", None)
    task_raw = raw_task_arg or paths.get("task")
    task_path = Path(task_raw).resolve() if task_raw else (i / "task.md")
    w.mkdir(parents=True, exist_ok=True)
    o.mkdir(parents=True, exist_ok=True)
    return {
        "work": w,
        "input": i,
        "output": o,
        "case_path": case_path,
        "task_path": task_path,
        "manager": mgr,
    }


def _load_case(ctx):
    try:
        obj = load(ctx["case_path"])
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def _ensure_state(ctx, case_id=None):
    st = ctx["manager"].init_or_load(
        skill_dir=ROOT,
        input_dir=ctx["input"],
        output_dir=ctx["output"],
        case_id=case_id,
    )
    st.setdefault("paths", {})["case"] = str(ctx["case_path"])
    if ctx["task_path"].is_file():
        st["paths"]["task"] = str(ctx["task_path"])
    if case_id:
        st["case_id"] = case_id
    return ctx["manager"].save(st)


def _redacted_replay(ctx):
    roots = [
        (ctx["work"], "W"),
        (ctx["input"], "I"),
        (ctx["output"], "O"),
        (ROOT.resolve(), "S"),
    ]

    def fmt(val):
        try:
            p = Path(val)
            if p.is_absolute():
                rp = p.resolve()
                for base, key in roots:
                    if rp.is_relative_to(base):
                        tail = str(rp.relative_to(base))
                        return "\"$" + key + "\"" + ("/" + shlex.quote(tail) if tail != "." else "")
                return "\"$W\"/external_path"
        except OSError:
            pass
        return shlex.quote(val)

    return "python3 -B " + " ".join(fmt(a) for a in sys.argv)


def _runner_trace(ctx, subcmd, status, exit_code):
    tp = ctx["work"] / "runner_trace.json"
    rows = lines(tp) if tp.is_file() else []
    if not isinstance(rows, list):
        rows = []
    rows.append(
        {
            "step": subcmd,
            "replay_cmd": _redacted_replay(ctx),
            "status": status,
            "exit_code": exit_code,
            "timestamp": now(),
        }
    )
    write(tp, rows)


def _emit(ctx, subcmd, obj, exit_code=0, quiet=False):
    _runner_trace(ctx, subcmd, "ok" if exit_code == 0 else "blocked", exit_code)
    if not quiet:
        text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, indent=2)
        print(truncate_text_bounded(text, HARD_MAX_CHARS))
    return exit_code


def _fail(ctx, subcmd, acc, next_cmd, quiet=False):
    write(ctx["work"] / f"{subcmd}_errors.json", acc.to_dict())
    try:
        _ensure_state(ctx)
        ctx['manager'].record_step_fail(subcmd, acc, next_cmd=next_cmd)
    except (OSError, ValueError):
        pass
    _runner_trace(ctx, subcmd, "blocked", 2)
    if not quiet:
        msg = acc.to_bounded_text(HARD_MAX_CHARS - 200) + f"\nnext_cmd: {next_cmd}"
        print(truncate_text_bounded(msg, HARD_MAX_CHARS))
    return 2


def _run_script(ctx, script_name, extra_args=(), timeout=240):
    cmd = [sys.executable, "-B", str(SCRIPTS / f"{script_name}.py"), "--work", str(ctx['work'])]
    cmd.extend(str(x) for x in extra_args)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=ENV, check=False)


def cmd_bootstrap(ctx, args):
    case = _load_case(ctx)
    cid = case.get("case_id") or case.get("id") or "unknown_case"
    _ensure_state(ctx, cid)
    schema, _ = contract(case)
    assets = []
    if ctx["input"].is_dir():
        for idx, p in enumerate(sorted(ctx["input"].rglob("*")), 1):
            if p.is_file() and not p.is_symlink():
                assets.append({"asset_id": f"A{idx:03d}", "path": str(p.relative_to(ctx['input']))})
            if idx >= 200:
                break
    next_cmd = entry_cmd("inventory")
    res = bootstrap_outputs(
        ctx["work"],
        ctx["output"],
        {"case_id": cid, "assets": assets, "tables": []},
        schema,
        current_step="bootstrap",
        next_cmd=next_cmd,
    )
    ctx["manager"].record_step_ok(
        "bootstrap",
        artifacts={"result": "result.json", "partial_diagnostics": "partial_diagnostics.json"},
        next_cmd=next_cmd,
        status="bootstrapped",
        case_id=cid,
    )
    return _emit(ctx, "bootstrap", {"step": "bootstrap", "case_id": cid, "assets_n": len(assets), **res, "next_cmd": next_cmd}, quiet=getattr(args, "quiet", False))


def cmd_inventory(ctx, args):
    acc = ErrorAccumulator("inventory")
    case = _load_case(ctx)
    cid = case.get("case_id") or case.get("id") or "unknown_case"
    _ensure_state(ctx, cid)
    if getattr(args, "bootstrap", False) and not (ctx["output"] / "result.json").is_file():
        cmd_bootstrap(ctx, argparse.Namespace(quiet=True))

    extra = ["--input", str(ctx["input"]), "--case", str(ctx["case_path"]), "--output", str(ctx["output"])]
    if ctx["task_path"].is_file():
        extra += ["--task", str(ctx["task_path"])]
    if getattr(args, "stdlib_only", False):
        extra.append("--stdlib-only")
    if getattr(args, "exclude", None):
        extra += ["--exclude", *args.exclude]
    proc = _run_script(ctx, "watch_inventory", extra)
    if proc.returncode != 0:
        acc.add(
            "INVENTORY_FAILED",
            (proc.stderr or proc.stdout).strip()[:600] or f"watch_inventory exited {proc.returncode}",
            path="$.inventory",
            fix_hint="Verify disjoint --input/--work/--output paths and readable case.json.",
        )
        return _fail(ctx, "inventory", acc, entry_cmd("inventory"), getattr(args, "quiet", False))

    inv = inventory(ctx["work"])
    bridge = {
        "case_id": inv.get("case_id"),
        "assets": [
            {
                "asset_id": a["asset_id"],
                "path": a["relpath"],
                "role": a.get("role"),
                "format": a.get("format"),
                "records": a.get("records", 0),
                "sha256": a.get("sha256"),
                "issue": a.get("issue"),
            }
            for a in inv.get("assets", [])
        ],
        "tables": [],
        "records_count": len(inv.get("records", [])),
        "previous_snapshot_count": len(inv.get("previous_snapshot", [])),
        "previous_snapshot_refs": inv.get("previous_snapshot_refs", []),
        "previous_window_ends": inv.get("previous_window_ends", []),
        "issues": inv.get("issues", []),
        "feed_health_states": inv.get("feed_health_states", []),
        "missing_declared": case.get("missing") or [],
    }
    write(ctx["work"] / "data_inventory.json", bridge)
    next_cmd = entry_cmd("plan", "--emit-skeleton")
    ctx["manager"].record_step_ok(
        "inventory",
        artifacts={"inventory": "watch_inventory.json", "chunks": "feed_chunks.json", "bridge": "data_inventory.json"},
        next_cmd=next_cmd,
        case_id=inv.get("case_id"),
    )
    return _emit(
        ctx,
        "inventory",
        {
            "step": "inventory",
            "case_id": inv.get("case_id"),
            "assets_n": len(inv["assets"]),
            "records_n": len(inv["records"]),
            "previous_snapshot_refs": inv["previous_snapshot_refs"],
            "issues": inv["issues"][:10],
            "next_cmd": next_cmd,
        },
        quiet=getattr(args, "quiet", False),
    )


def _inspect_page(ctx, args, items, flag):
    cap = max(200, min(HARD_MAX_CHARS, int(args.max_chars or HARD_MAX_CHARS)))
    page = paginate_items(
        items,
        offset=args.offset,
        limit=args.limit,
        max_chars=cap,
        cursor=args.cursor,
        search=args.search,
        regex=args.regex,
        cmd_prefix=entry_cmd("inspect", flag),
    )
    return _emit(ctx, "inspect", page["rendered"], quiet=getattr(args, "quiet", False))


def cmd_inspect(ctx, args):
    if args.state:
        st = ctx["manager"].load() if ctx["manager"].exists() else {"status": "uninitialized"}
        return _inspect_page(ctx, args, json.dumps(st, ensure_ascii=False, indent=2).splitlines(), "--state")
    if args.contract:
        schema, notes = contract(_load_case(ctx))
        txt = json.dumps({"output_contract": schema, "notes": notes}, ensure_ascii=False, indent=2)
        return _inspect_page(ctx, args, txt.splitlines(), "--contract")
    if args.case:
        return _inspect_page(ctx, args, json.dumps(_load_case(ctx), ensure_ascii=False, indent=2).splitlines(), "--case")
    if args.task:
        txt = ctx["task_path"].read_text(encoding="utf-8") if ctx["task_path"].is_file() else "(task.md unavailable)"
        return _inspect_page(ctx, args, txt.splitlines(), "--task")
    if args.skeleton_hints:
        hp = ctx["work"] / "skeleton_hints.json"
        hints = load(hp) if hp.is_file() else {"note": "run plan --emit-skeleton first"}
        return _inspect_page(ctx, args, json.dumps(hints, ensure_ascii=False, indent=2).splitlines(), "--skeleton-hints")
    if args.plan:
        pp = ctx["work"] / "watch_plan.json"
        if not pp.is_file():
            pp = ctx["work"] / "plan_skeleton.json"
        obj = load(pp) if pp.is_file() else {"note": "no plan found"}
        return _inspect_page(ctx, args, json.dumps(obj, ensure_ascii=False, indent=2).splitlines(), "--plan")
    if args.payload:
        pp = ctx["work"] / "alert_payload.json"
        if not pp.is_file():
            pp = ctx["work"] / "payload_skeleton.json"
        obj = load(pp) if pp.is_file() else {"note": "no payload found"}
        return _inspect_page(ctx, args, json.dumps(obj, ensure_ascii=False, indent=2).splitlines(), "--payload")
    if args.report:
        rp = ctx["output"] / "report.md"
        txt = rp.read_text(encoding="utf-8") if rp.is_file() else "(report.md unavailable)"
        return _inspect_page(ctx, args, txt.splitlines(), "--report")

    inv = inventory(ctx["work"])
    docs = lines(chunks_file(ctx["work"]))
    if args.snapshot:
        rows = inv["previous_snapshot"]
        flag = "--snapshot"
    elif args.ref_graph:
        rows = inv["reference_graph_edges"]
        flag = "--ref-graph"
    elif args.faults:
        rows = inv["issues"] + inv["feed_health_states"]
        flag = "--faults"
    elif args.clusters:
        dp = ctx["work"] / "delta_dedup_results.json"
        rows = load(dp)["clusters"] if dp.is_file() else []
        flag = "--clusters"
    elif args.list or args.summary:
        rows = inv["assets"]
        flag = "--list" if args.list else "--summary"
    else:
        rows = docs
        flag = ""

    filtered = []
    for x in rows:
        if args.feed and args.feed not in [x.get("asset_id"), x.get("source_asset_id")] + as_list(x.get("source_feeds")):
            continue
        if isinstance(x, dict) and x.get("in_references") and not args.include_references:
            continue
        if args.record and args.record not in [
            str(x.get("anchor", "")).split(":")[-1],
            x.get("raw_record_id"),
            x.get("canonical_work_id"),
        ] + as_list(x.get("merged_raw_ids")):
            continue
        filtered.append(x)
    return _inspect_page(ctx, args, filtered or ["(no matching rows)"], flag)


def _extract_query_terms(query):
    try:
        boolean(query, "")
    except Exception:
        return ([], [])
    tokens = re.findall(r"\"[^\"]*\"|[()]|[^\s()\"]+", query)
    inc, exc = [], []
    neg = False
    depth_neg = []
    for tok in tokens:
        up = tok.upper()
        if up == "NOT":
            neg = True
            continue
        if up == "(":
            depth_neg.append(neg)
            neg = False
            continue
        if up == ")":
            if depth_neg:
                depth_neg.pop()
            neg = False
            continue
        if up in ("AND", "OR"):
            continue
        clean = tok.strip("\"").strip()
        is_neg = neg or any(depth_neg)
        if clean:
            target = exc if is_neg else inc
            if clean not in target:
                target.append(clean)
        neg = False
    return (inc, exc)


def _build_plan_skeleton(ctx, inv, case, nodes):
    controls = {x["asset_id"] for x in inv["assets"] if x["role"] in ("control_meta", "subscription_policy")}
    control_nodes = [n for n in nodes.values() if n["asset_id"] in controls]
    policy_ids = {x["asset_id"] for x in inv["assets"] if x["role"] == "subscription_policy"}
    policy_nodes = [n for n in control_nodes if n["asset_id"] in policy_ids]
    pref_nodes = policy_nodes or control_nodes
    body = "\n".join(n["text"] for n in control_nodes)

    topic = scalar(case.get("subscription_topic"))
    if not topic:
        for n in pref_nodes:
            for ln in n["text"].splitlines():
                s = ln.strip(" #*-\t")
                if s and not s.startswith("```") and len(s) >= 3:
                    topic = s[:120]
                    break
            if topic:
                break
    topic = topic or "local literature watch"

    bquery = scalar(case.get("boolean_query"))
    if not bquery:
        for n in pref_nodes:
            for ln in n["text"].splitlines():
                s = ln.strip()
                if re.search(r"\b(AND|OR|NOT)\b", s) and not s.startswith("```"):
                    bquery = s
                    break
            if bquery:
                break
    if not bquery:
        bquery = ("\"" + topic + "\"") if " " in topic else topic

    inc_from_q, exc_from_q = _extract_query_terms(bquery)

    topic_terms = case.get("topic_terms") if case.get("topic_terms") is not None else (inc_from_q or [topic])
    exclusion_terms = case.get("exclusion_terms") if case.get("exclusion_terms") is not None else exc_from_q
    scope_inc = case.get("scope_inclusion") if case.get("scope_inclusion") is not None else list(topic_terms)
    scope_exc = case.get("scope_exclusion") if case.get("scope_exclusion") is not None else list(exclusion_terms)
    scope_con = case.get("scope_constraints")
    if scope_con is None:
        scope_con = ["local"] if "local" in body.lower() else []

    case_wm = as_dict(case.get("watermark_policy"))
    case_win = as_dict(case.get("window"))
    pdates = sorted(set(policy_dates(body)))
    w_start = utc(case.get("window_start_utc") or case_wm.get("window_start_utc") or case_win.get("window_start_utc"))
    w_end = utc(case.get("window_end_utc") or case_wm.get("window_end_utc") or case_win.get("window_end_utc"))
    if not w_start and pdates:
        w_start = utc(pdates[0] + "T00:00:00Z")
    if not w_end and pdates:
        w_end = utc(pdates[-1] + "T23:59:59Z")

    lookback = case.get("lookback_days")
    if lookback is None:
        lookback = case_wm.get("lookback_days")
    if lookback is None:
        m_lb = re.search(r"(?:lookback\w*|回溯)\D{0,8}(\d+)\b", body, re.I)
        lookback = int(m_lb.group(1)) if m_lb else RULES["default_lookback_days"]

    boundary_mode = case.get("boundary_mode") or case_wm.get("boundary_mode") or RULES["default_boundary"]
    wm = {
        "window_start_utc": w_start or "",
        "window_end_utc": w_end or "",
        "lookback_days": lookback,
        "boundary_mode": boundary_mode,
        "dual_clock_policy": {
            "primary_incremental_clock": "indexed_date",
            "publication_clock": "published_date",
        },
        "missing_date_policy": "hold_for_manual_or_advisory",
    }
    if inv["previous_snapshot_refs"]:
        wm["previous_snapshot_ref"] = inv['previous_snapshot_refs'][0]
    else:
        wm['baseline_mode'] = "cold_start_initial_snapshot"

    ev_list = []
    seen_anchors = set()
    for n in pref_nodes + control_nodes:
        if n["anchor"] in seen_anchors:
            continue
        lines_n = [ln.strip() for ln in n["text"].splitlines() if ln.strip() and not ln.strip().startswith("```")]
        if lines_n:
            ev_list.append({"anchor": n["anchor"], "quote": lines_n[0][:140]})
            seen_anchors.add(n["anchor"])
        if len(ev_list) >= 4:
            break

    plan_skel = {
        "subscription_topic": topic,
        "boolean_query": bquery,
        "topic_terms": topic_terms,
        "exclusion_terms": exclusion_terms,
        "scope_constraints": scope_con,
        "scope_inclusion": scope_inc,
        "scope_exclusion": scope_exc,
        "watermark_policy": wm,
        "dedup_policy": {
            "keys": list(RULES["keys"]),
            "retraction_bypass_dedup": True,
        },
        "retry_policy": {
            "idempotent": True,
            **RULES["retry"],
        },
        "evidence": ev_list,
    }
    return plan_skel, control_nodes


_STRUCTURAL_LINE_RE = re.compile(
    r"^(?:[\[\]{},]+|\"[^\"]+\"\s*:\s*[\[{]+\s*,?)$"
)


def _is_structural_quote(q):
    s = (q or "").strip()
    if not s or len(s) < 3:
        return True
    return bool(_STRUCTURAL_LINE_RE.fullmatch(s))


def _pick_verbatim_quote(text, preferred=""):
    if preferred and len(preferred.strip()) >= 2 and not _is_structural_quote(preferred) and quote_in_text(preferred, text):
        return preferred
    lines_clean = [ln.strip() for ln in text.splitlines() if ln.strip() and not _is_structural_quote(ln.strip())]
    for s in lines_clean:
        if not s.startswith("#") and len(s) >= 4:
            return s[:140]
    for s in lines_clean:
        if len(s) >= 4:
            return s[:140]
    for m in re.finditer(r"\"([^\"]{4,120})\"", text):
        cand = m.group(1).strip()
        if cand and not _is_structural_quote(cand) and not re.fullmatch(r"[a-z_]+", cand):
            return cand
    for m in re.finditer(r"\"(status|code|error|title|doi|name)\"\s*:\s*\"([^\"]{2,100})\"", text, re.I):
        frag = f"\"{m.group(1)}\":\"{m.group(2)}\""
        if quote_in_text(frag, text):
            return frag
        if quote_in_text(m.group(2), text):
            return m.group(2)
    for ln in text.splitlines():
        s = ln.strip()
        if s and not s.startswith("{"):
            return s[:140]
    return text.strip()[:140]


def _pick_version_evidence(r, inv, nodes):
    raw_by_anchor = {y["anchor"]: y for y in inv["records"]}
    for anchor in r["anchors"]:
        if anchor not in nodes or anchor not in raw_by_anchor:
            continue
        raw = raw_by_anchor[anchor]
        facts = version_facts(raw)
        if not facts:
            continue
        f_dump = dump(facts)
        txt = nodes[anchor]["text"]
        cands = []
        for k in ("arxiv_id", "arxiv", "eprint", "id", "url", "doi", "do", "version", "update_type", "version_state", "title"):
            v = facts.get(k) or facts.get(k.upper())
            if isinstance(v, str) and v.strip():
                cands.append(v.strip())
        for rel_k in ("relation", "update-to"):
            val = facts.get(rel_k)
            if val:
                for m in re.finditer(r"\"([A-Za-z0-9._:/+-]{4,})\"", dump(val)):
                    cands.append(m.group(1))
        for k, v in facts.items():
            if isinstance(v, bool) and v:
                cands.append("\"" + k + "\":true")
                cands.append(k)
            elif isinstance(v, str) and v.strip():
                cands.append(v.strip())
        for cand in cands:
            if quote_in_text(cand, txt) and quote_in_text(cand, f_dump):
                return anchor, cand
    return r["anchors"][0], ""



_BASE_CONTRACT_FIELDS = frozenset({
    "case_id", "status", "summary", "subscription_summary", "watermark_window",
    "conservation_summary", "incremental_alerts", "pending_review",
    "suppressed_and_filtered_summary", "lifecycle_counts", "feed_health_and_retries",
    "reference_graph_links", "next_watermark_ref", "claims", "sources",
    "uncertainty", "change_records", "answers", "missing_metadata_fields",
    "human_review_items",
})


def _collect_schema_requirements(schema):
    if not isinstance(schema, dict):
        return [], [], {}, []
    root = deref(schema, schema)
    req = set(as_list(root.get("required")))
    on_complete = set()
    for sub in as_list(root.get("allOf")):
        s_node = deref(sub, schema)
        if not isinstance(s_node, dict):
            continue
        req.update(as_list(s_node.get("required")))
        if "if" in s_node and "then" in s_node:
            if_node = deref(s_node['if'], schema)
            then_node = deref(s_node['then'], schema)
            st_prop = as_dict(as_dict(if_node.get("properties")).get("status"))
            if (
                not st_prop
                or st_prop.get("const") == "complete"
                or "complete" in as_list(st_prop.get("enum"))
            ):
                on_complete.update(as_list(as_dict(then_node).get("required")))
    all_req = sorted(req | on_complete)
    extra_req = sorted(set(all_req) - _BASE_CONTRACT_FIELDS)
    props = as_dict(root.get("properties"))
    extra_schemas = {k: deref(props[k], schema) for k in extra_req if k in props}
    return all_req, extra_req, extra_schemas, sorted(on_complete - _BASE_CONTRACT_FIELDS)


def _format_work_rationale(r):
    cat = r["lifecycle_category"]
    terms = "、".join(r.get("matched_query_terms") or [])
    merged = r.get("merged_raw_ids") or []
    _fv = lambda s: ("v" + s) if re.fullmatch(r"\d+", s or "") else (s or "—")
    vfrom = _fv(r.get("version_chain_from"))
    vto = _fv(r.get("version_chain_to"))
    pub = r.get("published_date_utc") or ""
    idx = r.get("indexed_date_utc") or ""
    codes = "、".join(r.get("reason_codes") or [])
    if cat == "retraction_or_withdrawal_alert":
        clock_note = f"入库时钟 {idx}" if idx else "当前撤稿通知未附独立日期，依托历史快照强标识匹配（SNAPSHOT_MATCH）"
        return f"撤稿穿透告警（{vfrom} → {vto}）：{clock_note}触发 RETRACTION_BYPASS 穿透已见抑制，优先隔离告警（{codes}）。"
    if cat == "preprint_to_journal_upgrade":
        if pub or idx:
            clock_note = f"双时钟（发表 {pub or '—'} / 入库 {idx or '—'}）"
        else:
            clock_note = "当前期刊正式版更新未附独立日期，依托快照强标识关联（SNAPSHOT_MATCH）"
        return f"预印本转期刊正式版（{vfrom} → {vto}）：{clock_note}触发 JOURNAL_UPGRADE 串联版本链（{codes}）。"
    if cat == "erratum_or_version_revision":
        clock_note = f"入库时钟 {idx}" if idx else "依托快照版本比对（SNAPSHOT_MATCH）"
        return f"版本修订/勘误更新（{vfrom} → {vto}）：{clock_note}检出 VERSION_CHANGED，需复核更新字段原句（{codes}）。"
    if cat == "lagged_backfill_new_to_user":
        return f"跨窗滞后补回（发表 {pub or '—'} / 入库 {idx or '—'}）：命中主题词 {terms or '订阅条件'}，依 indexed_date 回溯窗口检出（{codes}）。"
    if cat == "missing_date_ambiguous":
        miss = "、".join(r.get("missing_metadata_fields") or ["日期"])
        cwid = r["canonical_work_id"]
        return f"日期待人工复核（{cwid}）：命中主题词 {terms or '订阅条件'}，因缺失关键字段（{miss}）依 DATE_UNCERTAIN 单列待审且暂不并入基线。"
    merge_note = "（批内归并 " + ", ".join(merged) + "）" if len(merged) > 1 else ""
    cb = r["clock_basis"]
    return f"窗口内新发表（发表 {pub or '—'} / 入库 {idx or '—'}）：命中主题词 {terms or '订阅条件'}{merge_note}，依 {cb} 判定为新增推送（{codes}）。"


def _pick_distinct_node(candidates, used_anchors, nodes, preferred_terms=()):
    for cand in candidates:
        a = cand if isinstance(cand, str) else cand.get("anchor", "")
        if not a or a not in nodes or a in used_anchors:
            continue
        q = _pick_verbatim_quote(nodes[a]["text"])
        if not _is_structural_quote(q):
            return a, q
    for a, node in nodes.items():
        if a in used_anchors or node.get("in_references"):
            continue
        txt = node.get("text", "")
        if preferred_terms and not any(t.lower() in txt.lower() for t in preferred_terms):
            continue
        q = _pick_verbatim_quote(txt)
        if not _is_structural_quote(q):
            return a, q
    return "", ""


def _build_payload_skeleton(ctx, inv, p, d, case, nodes):
    works = d["clusters"]
    alerts_src = [r for r in works if not r["suppress_push"] or r["human_review_required"]]
    rationales = []
    for r in alerts_src:
        ea = next((a for a in r["anchors"] if a in nodes), r["anchors"][0])
        eq = _pick_verbatim_quote(nodes[ea]["text"], r.get("title", ""))
        item = {
            "canonical_work_id": r["canonical_work_id"],
            "screening_rationale": _format_work_rationale(r),
            "evidence_anchor": ea,
            "evidence_quote": eq,
        }
        if r["lifecycle_category"] in TAX["categories"][2:5]:
            va, vq = _pick_version_evidence(r, inv, nodes)
            if va != ea:
                item["version_anchor"] = va
            item["version_quote"] = vq
        rationales.append(item)

    suppressed_notes = [
        r["canonical_work_id"] + " (" + r["lifecycle_category"] + ": " + "、".join(r.get("reason_codes") or []) + ")"
        for r in works
        if r["suppress_push"] and not r["human_review_required"]
    ]
    review_items = [
        r["canonical_work_id"] + " 缺失发表或索引日期待人工复核（DATE_UNCERTAIN）"
        for r in works
        if r["human_review_required"]
    ]
    disclosures = limits(inv, d)

    controls = {x["asset_id"] for x in inv["assets"] if x["role"] in ("control_meta", "subscription_policy")}
    control_nodes = [n for n in nodes.values() if n["asset_id"] in controls and not n.get("in_references")]
    rec_nodes = [n for n in nodes.values() if n["asset_id"] not in controls and not n.get("in_references")]
    first_ctrl = p["evidence"][0] if p.get("evidence") else (
        {"anchor": control_nodes[0]["anchor"], "quote": _pick_verbatim_quote(control_nodes[0]["text"])}
        if control_nodes else {"anchor": "", "quote": ""}
    )

    c = d["lifecycle_counts"]
    win = p["watermark_policy"]
    hist_refs = inv.get("previous_snapshot_refs") or []
    rat_by_cw = {x["canonical_work_id"]: x for x in rationales}

    used_anchors = set()
    c1_a = first_ctrl["anchor"]
    c1_q = first_ctrl["quote"]
    if c1_a:
        used_anchors.add(c1_a)
    base_txt = "基线 " + ", ".join(hist_refs) if hist_refs else "冷启动模式 cold_start_initial_snapshot"
    sub_topic = p["subscription_topic"]
    wstart = win["window_start_utc"]
    wend = win["window_end_utc"]
    lbd = win.get("lookback_days", 14)
    c1_txt = f"订阅主题「{sub_topic}」限定本地快照与双时钟窗口 {wstart} 至 {wend}（lookback_days={lbd}，{base_txt}）。"

    health_assets = {x["asset_id"] for x in inv["assets"] if x["role"] == "retry_or_import_state"}
    health_cands = [n["anchor"] for n in rec_nodes if n["asset_id"] in health_assets] + [
        n["anchor"] for n in rec_nodes if any(tok in n["text"].lower() for tok in ("recovered", "rate_limited", "timeout", "retry_count", "schema_drift"))
    ] + [n["anchor"] for n in rec_nodes]
    c2_a, c2_q = _pick_distinct_node(health_cands, used_anchors, nodes)
    if c2_a in nodes:
        for kw in ("recovered", "rate_limited", "timeout", "schema_drift", "permission_denied", "retry_count"):
            for ln in nodes[c2_a]["text"].splitlines():
                ls = ln.strip()
                if kw in ls.lower() and not _is_structural_quote(ls) and len(ls) <= 140:
                    c2_q = ls
                    break
            if kw in c2_q.lower():
                break
    if not c2_a:
        c2_a, c2_q = first_ctrl["anchor"], first_ctrl["quote"]
    else:
        used_anchors.add(c2_a)
    feed_ids = "、".join(x["asset_id"] for x in inv["assets"] if x["role"] == "incremental_feed_batch") or "无"
    unresolved_cnt = sum(1 for x in inv.get("feed_health_states", []) if not x.get("resolved"))
    n_corrupt = c["corrupt_or_unparseable_count"]
    if disclosures:
        c2_txt = f"已盘点增量来源 {feed_ids}，存在边界异常需披露并限为 partial，损坏 {n_corrupt}。"
    elif unresolved_cnt:
        c2_txt = f"已盘点增量来源 {feed_ids} 哈希与导入健康状态，存在待跟进导入状态记录，损坏 {n_corrupt}。"
    else:
        c2_txt = f"已盘点增量来源 {feed_ids} 哈希与导入健康状态，无未恢复边界阻塞，损坏 {n_corrupt}。"

    merged_works = [r for r in works if len(r.get("merged_raw_ids", [])) > 1]
    dedup_cands = [a for r in merged_works for a in r.get("anchors", [])] + [a for r in works for a in r.get("anchors", [])]
    c3_a, c3_q = _pick_distinct_node(dedup_cands, used_anchors, nodes)
    if not c3_a:
        c3_a, c3_q = first_ctrl["anchor"], first_ctrl["quote"]
    else:
        used_anchors.add(c3_a)
    m_desc = "、".join(r['canonical_work_id'] + "(" + ", ".join(r['merged_raw_ids']) + ")" for r in merged_works[:3])
    c3_txt = (
        f"强标识优先归并去重：候选总数 {c['total_raw_candidates']} 归并后形成规范文献 {c['total_canonical_works']}，"
        f"批内合并 {c['within_batch_dedup_merged_count']}" + (f"（含 {m_desc}）" if m_desc else "") + "。"
    )

    prio_cats = (
        "retraction_or_withdrawal_alert",
        "preprint_to_journal_upgrade",
        "erratum_or_version_revision",
        "lagged_backfill_new_to_user",
        "brand_new_publication",
    )
    push_sorted = sorted(
        [r for r in works if not r["suppress_push"]],
        key=lambda r: (prio_cats.index(r["lifecycle_category"]) if r["lifecycle_category"] in prio_cats else 9, r["canonical_work_id"]),
    )
    c4_anchors, c4_quotes = [], []
    seen_cats = set()
    for r in push_sorted:
        if r["lifecycle_category"] in seen_cats and len(c4_anchors) >= 1:
            continue
        rat = rat_by_cw.get(r["canonical_work_id"])
        if not rat:
            continue
        ea = rat["evidence_anchor"]
        if ea in nodes and ea not in c4_anchors and (ea not in used_anchors or not c4_anchors):
            c4_anchors.append(ea)
            c4_quotes.append(rat["evidence_quote"])
            seen_cats.add(r["lifecycle_category"])
        if len(c4_anchors) >= 3:
            break
    if not c4_anchors:
        c4_a, c4_q = _pick_distinct_node([n["anchor"] for n in rec_nodes], used_anchors, nodes)
        c4_anchors = [c4_a or first_ctrl["anchor"]]
        c4_quotes = [c4_q or first_ctrl["quote"]]
    used_anchors.update(c4_anchors)
    c4_lbls = "、".join(r['alert_id'] + "(" + r['canonical_work_id'] + ":" + r['lifecycle_category'] + ")" for r in push_sorted[:4])
    c4_txt = (
        f"生命周期告警共计提醒 {c['total_alert_push_items']}"
        f"（撤稿 {c['retraction_alert_count']}、升级 {c['preprint_upgrade_count']}、"
        f"修订 {c['erratum_revision_count']}、补回 {c['lagged_backfill_count']}、新刊 {c['brand_new_count']}）"
        + (f"，含 {c4_lbls}" if c4_lbls else "") + "。"
    )

    cons_works = [r for r in works if r['human_review_required'] or r['lifecycle_category'] in ("already_seen_duplicate", "out_of_scope_noise")]
    cons_cands = [a for r in cons_works for a in r.get("anchors", [])] + [
        n["anchor"] for n in rec_nodes if n["asset_id"] in set(hist_refs)
    ] + [n["anchor"] for n in rec_nodes]
    c5_a, c5_q = _pick_distinct_node(cons_cands, used_anchors, nodes)
    if not c5_a:
        c5_a, c5_q = c4_anchors[0], c4_quotes[0]
    else:
        used_anchors.add(c5_a)
    c5_txt = (
        f"严格守恒对账：候选 {c['total_raw_candidates']} = 规范 {c['total_canonical_works']} + 批内合并 {c['within_batch_dedup_merged_count']} + 损坏 {c['corrupt_or_unparseable_count']}；"
        f"抑制 {c['already_seen_suppressed_count']}、噪声 {c['out_of_scope_noise_count']}、待审 {c['pending_date_review_count']}。"
    )

    prose_assets = {x["asset_id"] for x in inv["assets"] if x["format"] in ("md", "txt", "pdf")}
    c6_cands = (
        [n["anchor"] for n in control_nodes if n["asset_id"] in prose_assets and n["anchor"] not in used_anchors]
        + [n["anchor"] for n in nodes.values() if n["asset_id"] in prose_assets and not n.get("in_references") and n["anchor"] not in used_anchors]
        + [n["anchor"] for n in control_nodes if n["anchor"] not in used_anchors]
        + [n["anchor"] for n in nodes.values() if not n.get("in_references") and n["anchor"] not in used_anchors]
    )
    c6_a, c6_q = _pick_distinct_node(c6_cands, used_anchors, nodes)
    if not c6_a:
        c6_a, c6_q = first_ctrl["anchor"], first_ctrl["quote"]
    else:
        used_anchors.add(c6_a)
    c6_txt = "仅基于只读本地快照回放与可验证回滚检查，引用图边仅作非权威上下文，提醒不构成科学结论。"

    claims = [
        {"id": "C01", "category": CATEGORIES[0], "text": c1_txt, "anchor": c1_a, "quote": c1_q},
        {"id": "C02", "category": CATEGORIES[1], "text": c2_txt, "anchor": c2_a, "quote": c2_q},
        {"id": "C03", "category": CATEGORIES[2], "text": c3_txt, "anchor": c3_a, "quote": c3_q},
        {
            "id": "C04",
            "category": CATEGORIES[3],
            "text": c4_txt,
            "anchor": c4_anchors[0],
            "quote": c4_quotes[0],
            **({"anchors": c4_anchors, "quotes": c4_quotes} if len(c4_anchors) > 1 else {}),
        },
        {"id": "C05", "category": CATEGORIES[4], "text": c5_txt, "anchor": c5_a, "quote": c5_q},
        {"id": "C06", "category": CATEGORIES[5], "text": c6_txt, "anchor": c6_a, "quote": c6_q},
    ]

    schema, _ = contract(case)
    _, extra_req, extra_schemas, _ = _collect_schema_requirements(schema)

    answers = []
    for key, qs in case.items():
        if "question" in key and isinstance(qs, list):
            for j, q in enumerate(qs):
                qid = as_dict(q).get("id") or as_dict(q).get("question_id") or f"{key}.{j + 1}"
                qtxt = scalar(as_dict(q).get("question") or q).lower()
                ans_anchors = []
                ans_quotes = []
                if any(tok in qtxt for tok in ("baseline", "snapshot", "fault", "rate", "boundary", "recover", "基线", "快照", "故障", "限流")):
                    snap_desc = (
                        "已对照历史基线快照 " + ", ".join(hist_refs)
                        if hist_refs
                        else "本次为冷启动初始快照（cold_start_initial_snapshot，无历史基线）"
                    )
                    f_desc = (
                        "存在未恢复边界异常（" + ", ".join(x['code'] for x in disclosures) + "）"
                        if disclosures
                        else "本地导入重试状态均已恢复，无未恢复边界阻塞"
                    )
                    if c2_a and c2_a not in ans_anchors:
                        ans_anchors.append(c2_a)
                        ans_quotes.append(c2_q)
                    if c1_a and c1_a not in ans_anchors:
                        ans_anchors.append(c1_a)
                        ans_quotes.append(c1_q)
                    ans_text = (
                        f"{snap_desc}；{f_desc}。"
                        f"候选总数 {c['total_raw_candidates']}，规范文献 {c['total_canonical_works']}，损坏 {c['corrupt_or_unparseable_count']}；所有判定仅基于本地快照。"
                    )
                else:
                    bits = []
                    for r in push_sorted[:6]:
                        cw = r["canonical_work_id"]
                        t = scalar(r.get("title")).strip()
                        rat = rat_by_cw.get(cw, {})
                        ea = rat.get("evidence_anchor", "")
                        _fv = lambda s: ("v" + s) if re.fullmatch(r"\d+", s or "") else (s or "—")
                        vinfo = _fv(r.get('version_chain_from')) + "→" + _fv(r.get('version_chain_to'))
                        lbl = r['alert_id'] + f"({cw}/" + r['lifecycle_category'] + f":{vinfo}"
                        if t and 8 <= len(t) <= 100 and quote_in_text(t, nodes.get(ea, {}).get("text", "")):
                            lbl += f":「{t}」)"
                        else:
                            lbl += ")"
                        bits.append(lbl)
                        if rat and ea and ea not in ans_anchors:
                            ans_anchors.append(ea)
                            ans_quotes.append(rat["evidence_quote"])
                    detail = ("重点告警包括 " + "、".join(bits) + "。") if bits else ""
                    ans_text = (
                        f"窗口 {wstart} 至 {wend}（回溯 {lbd} 天）："
                        f"候选 {c['total_raw_candidates']}，归并后 {c['total_canonical_works']}，"
                        f"新增提醒 {c['total_alert_push_items']}（新刊 {c['brand_new_count']}、补回 {c['lagged_backfill_count']}、"
                        f"升级 {c['preprint_upgrade_count']}、修订 {c['erratum_revision_count']}、撤稿 {c['retraction_alert_count']}），"
                        f"待审 {c['pending_date_review_count']}。{detail}所有判定仅基于本地快照。"
                    )
                fallback_a = first_ctrl["anchor"] or (rec_nodes[0]["anchor"] if rec_nodes else "")
                fallback_q = first_ctrl["quote"] or (_pick_verbatim_quote(rec_nodes[0]["text"]) if rec_nodes else "")
                ans_obj = {
                    "id": qid,
                    "text": ans_text,
                    "anchor": ans_anchors[0] if ans_anchors else fallback_a,
                    "quote": ans_quotes[0] if ans_quotes else fallback_q,
                }
                if len(ans_anchors) > 1:
                    ans_obj["anchors"] = ans_anchors
                    ans_obj["quotes"] = ans_quotes
                answers.append(ans_obj)

    contract_values = {}
    for k in extra_req:
        spec = as_dict(extra_schemas.get(k))
        ty = spec.get("type")
        accepts_str = (ty == "string") or (isinstance(ty, list) and "string" in ty) or (not ty and not spec.get("properties"))
        if accepts_str:
            fault_note = "存在未恢复边界故障。" if disclosures else "本地导入状态已恢复，无未恢复边界故障。"
            val = (
                f"本地快照 {wstart} 至 {wend}："
                f"候选总数 {c['total_raw_candidates']}，规范文献 {c['total_canonical_works']}，"
                f"新增提醒 {c['total_alert_push_items']}，历史抑制 {c['already_seen_suppressed_count']}，"
                f"范围外噪声 {c['out_of_scope_noise_count']}，待复核 {c['pending_date_review_count']}；"
                f"{fault_note}仅限本地快照。"
            )
            max_len = spec.get("maxLength")
            if isinstance(max_len, int) and max_len > 0 and len(val) > max_len:
                val = f"本地快照：候选 {c['total_raw_candidates']}，规范 {c['total_canonical_works']}，提醒 {c['total_alert_push_items']}。"[:max_len]
            contract_values[k] = val
        elif ty == "array" or (isinstance(ty, list) and "array" in ty):
            items_spec = deref(as_dict(spec.get("items")), schema)
            if items_spec.get("type") == "object":
                item_props = as_dict(items_spec.get("properties"))
                arr = []
                for x in push_sorted[:5]:
                    obj = {"alert_id": x["alert_id"], "canonical_work_id": x["canonical_work_id"], "lifecycle_category": x["lifecycle_category"]}
                    arr.append({pk: obj[pk] for pk in item_props if pk in obj} or obj)
                contract_values[k] = arr
            elif items_spec.get("type") in ("integer", "number"):
                contract_values[k] = [c["total_alert_push_items"]]
            else:
                contract_values[k] = [x["alert_id"] + ":" + x["canonical_work_id"] for x in push_sorted[:5]]
        elif ty == "object" or (isinstance(ty, list) and "object" in ty):
            contract_values[k] = {"window_end_utc": wend, "total_alert_push_items": c["total_alert_push_items"]}
        elif ty in ("integer", "number") or (isinstance(ty, list) and ("integer" in ty or "number" in ty)):
            contract_values[k] = c["total_alert_push_items"]
        elif ty == "boolean" or (isinstance(ty, list) and "boolean" in ty):
            kl = k.lower()
            if kl.startswith(("no_", "zero_", "without_")) or any(tok in kl for tok in ("complete", "recovered", "healthy", "verified", "rollback", "clean", "all_ok")):
                contract_values[k] = not bool(disclosures)
            elif any(tok in kl for tok in ("fault", "error", "block", "unrecovered", "partial", "incomplete", "fail", "risk")):
                contract_values[k] = bool(disclosures)
            elif any(tok in kl for tok in ("review", "pending", "hold", "manual")):
                contract_values[k] = bool(c.get("pending_date_review_count", 0))
            else:
                contract_values[k] = not bool(disclosures)

    uncertainty = ["仅限本地快照与给定水位窗口，未执行在线检索或全文精读，提醒不构成科学结论。"]
    if case.get("missing"):
        uncertainty.append("工单声明缺失项: " + ", ".join(str(m) for m in many(case["missing"])))

    return {
        "alert_rationales": rationales,
        "excluded_or_suppressed_notes": suppressed_notes,
        "feed_issue_disclosures": disclosures,
        "human_review_items": review_items,
        "claims": claims,
        "answers": answers,
        "uncertainty": uncertainty,
        "contract_values": contract_values,
    }


def cmd_plan(ctx, args):
    acc = ErrorAccumulator("plan")
    _ensure_state(ctx)
    quiet = getattr(args, "quiet", False)
    if not (ctx["work"] / "watch_inventory.json").is_file():
        acc.add("INVENTORY_MISSING", "watch_inventory.json not found; run inventory first", path="$", fix_hint="Run " + entry_cmd("inventory", "--bootstrap"))
        return _fail(ctx, "plan", acc, entry_cmd("inventory", "--bootstrap"), quiet)

    inv = inventory(ctx["work"])
    case = _load_case(ctx)
    schema, _ = contract(case)
    nodes = evidence(ctx["work"])

    if args.emit_skeleton:
        plan_skel, control_nodes = _build_plan_skeleton(ctx, inv, case, nodes)
        payload_skel = {
            "alert_rationales": [],
            "excluded_or_suppressed_notes": [],
            "feed_issue_disclosures": [x for x in inv["issues"] if x["severity"] == "boundary"],
            "human_review_items": [],
            "claims": [],
            "answers": [],
            "uncertainty": ["仅限本地快照，未实际发送，提醒不构成科学结论。"],
            "contract_values": {},
        }
        req_fields, extra_req, extra_schemas, extra_on_complete = _collect_schema_requirements(schema)
        wm_s = plan_skel.get("watermark_policy") or {}
        hints = {
            "case_id": inv.get("case_id"),
            "plan_ready": bool(wm_s.get("window_start_utc") and wm_s.get("window_end_utc")),
            "previous_snapshot_refs": inv.get("previous_snapshot_refs", []),
            "previous_window_ends": inv.get("previous_window_ends", []),
            "issues": inv.get("issues", []),
            "control_anchors": [{"anchor": n["anchor"], "excerpt": n["text"].splitlines()[0][:120]} for n in control_nodes[:12]],
            "required_contract_fields": req_fields,
            "extra_required_contract_fields": extra_req,
            "extra_required_on_complete": extra_on_complete,
            "extra_required_contract_schemas": extra_schemas,
            "missing_declared": case.get("missing") or [],
            "prose_rules_hint": "Arabic numbers in answers/contract_values/claims must match machine counts, ISO/valid dates, IDs (CW001/A001/R01/DOI/arXiv/PMID), or sit inside verbatim quotes.",
            "questions": [
                {"id": as_dict(q).get("id") or as_dict(q).get("question_id") or f"{k}.{j + 1}", "question": q}
                for k, qs in case.items() if "question" in k and isinstance(qs, list)
                for j, q in enumerate(qs)
            ],
        }
        assert not has_placeholder_guard(plan_skel)
        assert not has_placeholder_guard(payload_skel)
        write(ctx["work"] / "plan_skeleton.json", plan_skel)
        if not (ctx["work"] / "payload_skeleton.json").is_file():
            write(ctx["work"] / "payload_skeleton.json", payload_skel)
        write(ctx["work"] / "skeleton_hints.json", hints)
        next_cmd = entry_cmd("plan", "--plan \"$W/plan_skeleton.json\"")
        return _emit(
            ctx,
            "plan_emit_skeleton",
            {
                "step": "plan_emit_skeleton",
                "plan_skeleton": "plan_skeleton.json",
                "skeleton_hints": "skeleton_hints.json",
                "previous_snapshot_refs": hints["previous_snapshot_refs"],
                "extra_required_contract_fields": extra_req,
                "next_cmd": next_cmd,
            },
            quiet=quiet,
        )

    if args.reuse_plan and (ctx["work"] / "plan_locked.json").is_file():
        p = load(ctx["work"] / "plan_locked.json")
        write(ctx["work"] / "watch_plan.json", p)
        next_cmd = entry_cmd("execute", "--rollback-verify")
        ctx["manager"].record_step_ok("plan", artifacts={"plan": "watch_plan.json", "lock": "rules_lock.json"}, next_cmd=next_cmd)
        return _emit(ctx, "plan", {"step": "plan", "reused": True, "next_cmd": next_cmd}, quiet=quiet)

    if args.plan:
        plan_path = Path(args.plan)
    elif (ctx["work"] / "plan.json").is_file():
        plan_path = ctx["work"] / "plan.json"
    elif (ctx["work"] / "watch_plan.json").is_file():
        plan_path = ctx["work"] / "watch_plan.json"
    else:
        plan_path = ctx["work"] / "plan_skeleton.json"

    if not plan_path.is_file():
        acc.add("PLAN_MISSING", f"Plan file not found: {plan_path}", path="$.plan", fix_hint="Run `plan --emit-skeleton` first.")
        return _fail(ctx, "plan", acc, entry_cmd("plan", "--emit-skeleton"), quiet)

    p = load(plan_path)
    hits = has_placeholder_guard(p)
    acc.check(not hits, "PLACEHOLDER_IN_PLAN", f"Banned placeholder tokens: {hits[:5]}", path="$.plan", fix_hint="Remove TODO/TBD/PLACEHOLDER tokens.")
    lock = audit_plan_acc(ctx["work"], inv, p, acc)
    if acc.has_errors or lock is None:
        return _fail(ctx, "plan", acc, entry_cmd("plan", "--plan \"" + str(plan_path) + "\""), quiet)

    write(ctx["work"] / "watch_plan.json", p)
    write(ctx["work"] / "rules_lock.json", lock)
    write(ctx["work"] / "plan_locked.json", p)
    trace(ctx["work"], "watermark_query_audit", p, lock)
    next_cmd = entry_cmd("execute", "--rollback-verify")
    ctx["manager"].record_step_ok("plan", artifacts={"plan": "watch_plan.json", "lock": "rules_lock.json"}, next_cmd=next_cmd)
    return _emit(ctx, "plan", {"step": "plan", "plan_sha256": lock["plan_sha256"], "next_cmd": next_cmd}, quiet=quiet)


def cmd_execute(ctx, args):
    acc = ErrorAccumulator("execute")
    _ensure_state(ctx)
    quiet = getattr(args, "quiet", False)
    if args.rollback_to:
        target = normalize_step_name(args.rollback_to)
        st = ctx["manager"].rollback_to(target)
        return _emit(ctx, "rollback", {"rolled_back_to": target, "completed_steps": st["completed_steps"], "next_cmd": entry_cmd(target)}, quiet=quiet)

    if args.resume_from and normalize_step_name(args.resume_from) in ("reconcile", "compile", "audit"):
        return cmd_run_auto(ctx, args)

    if args.plan:
        rc_plan = cmd_plan(ctx, argparse.Namespace(work=str(ctx["work"]), input=str(ctx["input"]), output=str(ctx["output"]), case=str(ctx["case_path"]), task=str(ctx["task_path"]), emit_skeleton=False, reuse_plan=False, plan=args.plan, quiet=True))
        if rc_plan != 0:
            return rc_plan
    if not (ctx["work"] / "watch_plan.json").is_file() or not (ctx["work"] / "rules_lock.json").is_file():
        acc.add("PLAN_NOT_LOCKED", "watch_plan.json or rules_lock.json missing", path="$.plan", fix_hint="Run `plan --plan $W/plan_skeleton.json` first.")
        return _fail(ctx, "execute", acc, entry_cmd("plan"), quiet)

    extra = ["--stdlib-only"] if getattr(args, "stdlib_only", False) else []
    proc = _run_script(ctx, "delta_dedup_and_lifecycle", extra)
    if proc.returncode != 0:
        acc.add("EXECUTE_FAILED", (proc.stderr or proc.stdout).strip()[:600] or "delta failed", path="$.execute", fix_hint="Check watch_plan.json and rules_lock.json.")
        return _fail(ctx, "execute", acc, entry_cmd("execute"), quiet)

    rb_proc = _run_script(ctx, "delta_dedup_and_lifecycle", ["--rollback-verify", *extra])
    if rb_proc.returncode != 0:
        acc.add("ROLLBACK_VERIFY_FAILED", (rb_proc.stderr or rb_proc.stdout).strip()[:600] or "rollback verify failed", path="$.rollback", fix_hint="Check previous_snapshot raw files.")
        return _fail(ctx, "execute", acc, entry_cmd("execute", "--rollback-verify"), quiet)

    inv = inventory(ctx["work"])
    p = load(ctx["work"] / "watch_plan.json")
    d = load(ctx["work"] / "delta_dedup_results.json")
    case = _load_case(ctx)
    nodes = evidence(ctx["work"])
    payload_skel = _build_payload_skeleton(ctx, inv, p, d, case, nodes)
    write(ctx["work"] / "payload_skeleton.json", payload_skel)
    write(ctx["work"] / "execution_results.json", {"lifecycle_counts": d["lifecycle_counts"], "rollback_verified": True})
    next_cmd = entry_cmd("reconcile", "--payload \"$W/payload_skeleton.json\"")
    ctx["manager"].record_step_ok(
        "execute",
        artifacts={"delta": "delta_dedup_results.json", "payload_skeleton": "payload_skeleton.json", "rollback": "rollback_verification.json"},
        next_cmd=next_cmd,
    )
    return _emit(
        ctx,
        "execute",
        {
            "step": "execute",
            "lifecycle_counts": d["lifecycle_counts"],
            "rollback_verified": True,
            "payload_skeleton": "payload_skeleton.json",
            "next_cmd": next_cmd,
        },
        quiet=quiet,
    )


def cmd_reconcile(ctx, args):
    acc = ErrorAccumulator("reconcile")
    _ensure_state(ctx)
    quiet = getattr(args, "quiet", False)
    if args.scaffold_draft:
        d = load(ctx["work"] / "delta_dedup_results.json") if (ctx["work"] / "delta_dedup_results.json").is_file() else {}
        c = d.get("lifecycle_counts") or {}
        n_raw = c.get("total_raw_candidates", 0)
        n_can = c.get("total_canonical_works", 0)
        n_alt = c.get("total_alert_push_items", 0)
        n_pen = c.get("pending_date_review_count", 0)
        p_obj = load(ctx["work"] / "watch_plan.json") if (ctx["work"] / "watch_plan.json").is_file() else {}
        inv_obj = load(ctx["work"] / "watch_inventory.json") if (ctx["work"] / "watch_inventory.json").is_file() else {}
        wm = p_obj.get("watermark_policy") or {}
        hist_refs = inv_obj.get("previous_snapshot_refs") or []
        mode_note = ("增量基线 " + ", ".join(hist_refs)) if hist_refs else "冷启动基线 cold_start_initial_snapshot"
        feed_names = "、".join(x["asset_id"] for x in inv_obj.get("assets", []) if x.get("role") == "incremental_feed_batch") or "无"
        sub_t = p_obj.get("subscription_topic", "—")
        ws = wm.get("window_start_utc", "—")
        we = wm.get("window_end_utc", "—")
        lb = wm.get("lookback_days", 14)
        n_mer = c.get("within_batch_dedup_merged_count", 0)
        n_cor = c.get("corrupt_or_unparseable_count", 0)
        n_bn = c.get("brand_new_count", 0)
        n_lb = c.get("lagged_backfill_count", 0)
        n_pu = c.get("preprint_upgrade_count", 0)
        n_er = c.get("erratum_revision_count", 0)
        n_rt = c.get("retraction_alert_count", 0)
        n_seen = c.get("already_seen_suppressed_count", 0)
        n_noise = c.get("out_of_scope_noise_count", 0)
        scaffold_lines = [
            "# 增量文献追踪研判摘要",
            "",
            f"- 订阅范围与水位：{sub_t}，窗口 {ws} 至 {we}（lookback_days={lb}，{mode_note}）。",
            f"- 来源覆盖与对账：本地增量来源 {feed_names}，候选总数 {n_raw}，规范文献 {n_can}，批内合并 {n_mer}，损坏 {n_cor}。",
            f"- 生命周期间质分布：新增提醒 {n_alt}（新刊 {n_bn}、补回 {n_lb}、升级 {n_pu}、修订 {n_er}、撤稿 {n_rt}），抑制 {n_seen}，噪声 {n_noise}，待复核 {n_pen}。",
            "- 边界声明：提醒仅覆盖只读本地输入快照，仅供人工筛查，不构成科学定论或全网实时覆盖。",
            "",
        ]
        scaffold_txt = "\n".join(scaffold_lines)
        write(ctx["work"] / "draft_scaffold.md", scaffold_txt)
        draft_p = ctx["work"] / "draft.md"
        if not draft_p.is_file() or not draft_p.read_text(encoding="utf-8").strip():
            write(draft_p, scaffold_txt)
        if not args.payload:
            return _emit(
                ctx,
                "reconcile_scaffold",
                {
                    "step": "reconcile_scaffold",
                    "draft_path": "draft.md",
                    "next_cmd": entry_cmd("run-auto", "--resume-from reconcile --payload \"$W/payload_skeleton.json\" --draft-report \"$W/draft.md\""),
                },
                quiet=quiet,
            )

    p_path = Path(args.payload) if args.payload else (
        ctx["work"] / "alert_payload.json" if (ctx["work"] / "alert_payload.json").is_file() else ctx["work"] / "payload_skeleton.json"
    )
    if not p_path.is_file():
        acc.add("PAYLOAD_MISSING", f"Payload file missing: {p_path}", path="$.payload", fix_hint="Run `execute` first to generate payload_skeleton.json.")
        return _fail(ctx, "reconcile", acc, entry_cmd("execute"), quiet)

    payload = load(p_path)
    hits = has_placeholder_guard(payload)
    acc.check(not hits, "PLACEHOLDER_IN_PAYLOAD", f"Banned placeholders: {hits[:5]}", path="$.payload", fix_hint="Remove TODO/TBD/FIXME markers.")
    d_arg = getattr(args, "draft_report", None)
    d_path = Path(d_arg) if d_arg else (ctx["work"] / "draft.md")
    draft = d_path.read_text(encoding="utf-8") if d_path.is_file() else ""
    if d_arg and draft.strip() and d_path != (ctx["work"] / "draft.md"):
        write(ctx["work"] / "draft.md", draft)
    if draft:
        dhits = has_placeholder_guard(draft)
        acc.check(not dhits, "PLACEHOLDER_IN_DRAFT", f"Banned placeholders in draft.md: {dhits[:5]}", path="$.draft")

    r, snippet = reconcile_acc(ctx['work'], payload, draft, acc)
    if acc.has_errors or r is None:
        return _fail(ctx, "reconcile", acc, entry_cmd("reconcile", "--payload \"" + str(p_path) + "\""), quiet)

    write(ctx["work"] / "alert_payload.json", payload)
    write(ctx["work"] / "reconciled_alerts.json", r)
    write(ctx["work"] / "verified_watch_snippet.md", snippet)
    write(
        ctx["work"] / "reconcile_source.json",
        {
            "source_name": p_path.name,
            "source_sha256": sha(p_path),
            "alert_payload_sha256": sha(ctx["work"] / "alert_payload.json"),
        },
    )
    trace(ctx["work"], "alert_and_evidence_reconciler", payload, r)
    next_cmd = entry_cmd("compile")
    ctx["manager"].record_step_ok("reconcile", artifacts={"reconciled": "reconciled_alerts.json"}, next_cmd=next_cmd)
    return _emit(ctx, "reconcile", {"step": "reconcile", "verified_alerts": len(r["alerts"]), "next_cmd": next_cmd}, quiet=quiet)


def cmd_compile(ctx, args):
    acc = ErrorAccumulator("compile")
    _ensure_state(ctx)
    quiet = getattr(args, "quiet", False)
    draft_path = Path(args.draft_report) if getattr(args, "draft_report", None) else (ctx["work"] / "draft.md")
    if draft_path.is_file():
        dtxt = draft_path.read_text(encoding="utf-8")
        dhits = has_placeholder_guard(dtxt)
        acc.check(not dhits, "PLACEHOLDER_IN_DRAFT", f"Draft contains banned placeholders: {dhits[:5]}", path="$.draft")
        doclaims = overclaim_guard(dtxt)
        acc.check(not doclaims, "OVERCLAIM_IN_DRAFT", f"Overclaim in draft: {doclaims[:5]}", path="$.draft")
    p_skel = ctx['work'] / "payload_skeleton.json"
    a_pay = ctx['work'] / "alert_payload.json"
    if not (ctx["work"] / "reconciled_alerts.json").is_file() or not a_pay.is_file():
        acc.add(
            "RECONCILE_MISSING",
            "reconciled_alerts.json / alert_payload.json missing; run reconcile before compile.",
            path="$.reconcile",
            fix_hint=entry_cmd("reconcile", "--payload \"$W/payload_skeleton.json\""),
        )
    else:
        rs_path = ctx["work"] / "reconcile_source.json"
        if rs_path.is_file():
            rs = load(rs_path)
            if rs.get("source_name") == "payload_skeleton.json" and p_skel.is_file() and sha(p_skel) != rs.get("source_sha256"):
                acc.add(
                    "STALE_RECONCILE",
                    "payload_skeleton.json was modified after last reconcile; re-run reconcile before compile.",
                    path="$.payload",
                    fix_hint=entry_cmd("reconcile", "--payload \"$W/payload_skeleton.json\""),
                )
            elif rs.get("alert_payload_sha256") and sha(a_pay) != rs.get("alert_payload_sha256"):
                acc.add(
                    "STALE_RECONCILE",
                    "alert_payload.json was modified after last reconcile; re-run reconcile before compile.",
                    path="$.payload",
                    fix_hint=entry_cmd("reconcile", "--payload \"$W/alert_payload.json\""),
                )
    proj_raw = getattr(args, "projection", None)
    if proj_raw:
        try:
            proj_obj = json.loads(proj_raw) if str(proj_raw).strip().startswith("{") else load(Path(proj_raw))
        except Exception as exc:
            acc.add("INVALID_PROJECTION", f"Cannot parse --projection: {exc}", path="$.projection")
            proj_obj = None
        if proj_obj is not None:
            bad_proj = (
                not isinstance(proj_obj, dict)
                or any(k in proj_obj for k in ("alert_rationales", "claims", "answers", "contract_values"))
                or any(not isinstance(v, str) for v in proj_obj.values())
            )
            if bad_proj:
                acc.add(
                    "INVALID_PROJECTION",
                    "--projection expects {custom_field: $.source_path}, NOT payload_skeleton.json/alert_payload.json.",
                    path="$.projection",
                    fix_hint="Put custom output_contract values in payload_skeleton.json['contract_values'], run reconcile --payload $W/payload_skeleton.json, then run compile without --projection.",
                )
    if acc.has_errors:
        return _fail(ctx, "compile", acc, entry_cmd("compile"), quiet)

    extra = ["--case", str(ctx["case_path"]), "--output", str(ctx["output"])]
    if not getattr(args, "no_append_missing_claims", False):
        extra.append("--append-missing-claims")
    if getattr(args, "draft_report", None):
        extra += ["--draft-report", str(args.draft_report)]
    if getattr(args, "projection", None):
        extra += ["--projection", str(args.projection)]
    proc = _run_script(ctx, "contract_compiler", extra)
    if proc.returncode != 0:
        acc.add("COMPILE_FAILED", (proc.stderr or proc.stdout).strip()[:600] or "compile failed", path="$.compile", fix_hint="Inspect alert_payload.json/draft.md and projection JSON, then re-run reconcile and compile.")
        return _fail(ctx, "compile", acc, entry_cmd("compile"), quiet)

    brief_txt = (ctx["output"] / "final_reply_brief.md").read_text(encoding="utf-8")
    next_cmd = entry_cmd("audit")
    ctx["manager"].record_step_ok("compile", artifacts={"candidate": "candidate.json", "result": "result.json"}, next_cmd=next_cmd)
    return _emit(ctx, "compile", {"step": "compile", "brief_tokens": estimate_tokens(brief_txt), "next_cmd": next_cmd}, quiet=quiet)


def cmd_audit(ctx, args):
    acc = ErrorAccumulator("audit")
    _ensure_state(ctx)
    quiet = getattr(args, "quiet", False)
    extra = ["--case", str(ctx["case_path"]), "--output", str(ctx["output"])]
    proc = _run_script(ctx, "consistency_auditor", extra)
    gate = load(ctx["work"] / "gate_report.json") if (ctx["work"] / "gate_report.json").is_file() else {}
    if proc.returncode != 0 or not gate.get("ok"):
        for msg in gate.get("blocking_issues") or [(proc.stderr or proc.stdout).strip()[:400] or "audit failed"]:
            acc.add("AUDIT_GATE_FAILED", str(msg), path="$.audit", fix_hint="; ".join(gate.get("fix_hints") or ["Inspect gate_report.json"]))
        return _fail(ctx, "audit", acc, entry_cmd("status"), quiet)

    brief_txt = (ctx["output"] / "final_reply_brief.md").read_text(encoding="utf-8")
    res = load(ctx["output"] / "result.json")
    return _emit(
        ctx,
        "audit",
        {
            "step": "audit",
            "status": gate.get("status"),
            "result_status": res.get("status"),
            "gates_passed_count": gate.get("gates_passed_count", len(gate.get("gates_passed", []))),
            "gates_total": gate.get("gates_total", 8),
            "brief_tokens": estimate_tokens(brief_txt),
            "next_cmd": "",
        },
        quiet=quiet,
    )


def cmd_status(ctx, args):
    st = ctx["manager"].load() if ctx["manager"].exists() else {"status": "uninitialized"}
    diag = load(ctx["work"] / "partial_diagnostics.json") if (ctx["work"] / "partial_diagnostics.json").is_file() else {}
    gate = load(ctx["output"] / "gate_report.json") if (ctx["output"] / "gate_report.json").is_file() else {}
    view = {
        "case_id": st.get("case_id"),
        "status": st.get("status"),
        "current_step": st.get("current_step"),
        "completed_steps": st.get("completed_steps"),
        "failed_step": st.get("failed_step"),
        "blocking_issues": st.get("blocking_issues", [])[:8],
        "resume_from_hint": st.get("resume_from_hint"),
        "next_cmd": st.get("next_cmd"),
        "gate_status": gate.get("status"),
        "gates_passed_count": gate.get("gates_passed_count"),
        "uncomputed_required_fields": diag.get("uncomputed_required_fields", []),
    }
    return _emit(ctx, "status", view, quiet=getattr(args, "quiet", False))


def cmd_run_auto(ctx, args):
    _ensure_state(ctx)
    if args.resume_from:
        start = normalize_step_name(args.resume_from)
    else:
        st = ctx["manager"].load() if ctx["manager"].exists() else {}
        done = set(st.get("completed_steps") or [])
        start = next((s for s in STEPS if s not in done), "audit") if done else "bootstrap"
    start_idx = STEPS.index(start)

    def sub(**kw):
        ns = argparse.Namespace(
            work=str(ctx["work"]), input=str(ctx["input"]), output=str(ctx["output"]),
            case=str(ctx["case_path"]), task=str(ctx["task_path"]), quiet=True,
            stdlib_only=getattr(args, "stdlib_only", False), bootstrap=False, exclude=None,
            emit_skeleton=False, reuse_plan=False, plan=getattr(args, "plan", None),
            rollback_to=None, resume_from=None, rollback_verify=True,
            scaffold_draft=False, payload=getattr(args, "payload", None),
            draft_report=getattr(args, "draft_report", None),
            projection=getattr(args, "projection", None),
            no_append_missing_claims=False,
        )
        for k, v in kw.items():
            setattr(ns, k, v)
        return ns

    seq = [
        ("bootstrap", "run", lambda: cmd_bootstrap(ctx, sub())),
        ("inventory", "run", lambda: cmd_inventory(ctx, sub())),
        ("plan", "emit", lambda: cmd_plan(ctx, sub(emit_skeleton=True, plan=None))),
        ("plan", "lock", lambda: cmd_plan(ctx, sub(emit_skeleton=False))),
        ("execute", "run", lambda: cmd_execute(ctx, sub())),
        ("reconcile", "run", lambda: cmd_reconcile(ctx, sub())),
        ("compile", "run", lambda: cmd_compile(ctx, sub())),
        ("audit", "run", lambda: cmd_audit(ctx, sub())),
    ]
    results = []
    for sname, kind, fn in seq:
        if STEPS.index(sname) < start_idx:
            continue
        if kind == "emit" and (ctx["work"] / "plan_skeleton.json").is_file():
            continue
        rc = fn()
        results.append({"step": sname, "kind": kind, "exit_code": rc})
        if rc != 0:
            st = ctx["manager"].load() if ctx["manager"].exists() else {}
            print(truncate_text_bounded(json.dumps({
                "run_auto": "blocked",
                "steps": results,
                "failed_step": sname,
                "blocking_issues": st.get("blocking_issues", [])[:6],
                "next_cmd": st.get("next_cmd") or entry_cmd("status"),
            }, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
            return rc
    st = ctx["manager"].load()
    gate = load(ctx["output"] / "gate_report.json") if (ctx["output"] / "gate_report.json").is_file() else {}
    brief_p = ctx["output"] / "final_reply_brief.md"
    brief_txt = brief_p.read_text(encoding="utf-8") if brief_p.is_file() else ""
    res_p = ctx["output"] / "result.json"
    res_obj = load(res_p) if res_p.is_file() else {}
    hints_p = ctx["work"] / "skeleton_hints.json"
    hints_obj = load(hints_p) if hints_p.is_file() else {}
    print(truncate_text_bounded(json.dumps({
        "run_auto": "ok",
        "status": st.get("status"),
        "result_status": res_obj.get("status"),
        "result_bytes": res_p.stat().st_size if res_p.is_file() else 0,
        "gate_status": gate.get("status"),
        "gates_passed_count": gate.get("gates_passed_count"),
        "completed_steps": st.get("completed_steps"),
        "extra_required_contract_fields": hints_obj.get("extra_required_contract_fields", []),
        "questions_count": len(hints_obj.get("questions") or []),
        "answers_count": len(res_obj.get("answers") or []),
        "lifecycle_counts": res_obj.get("lifecycle_counts"),
        "brief_preview": brief_txt[:900],
        "steps": results,
        "next_cmd": "",
    }, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
    return 0


def build_parser():
    p = argparse.ArgumentParser(description="S15 Card A unified Literature Discovery & Tracking CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_common(sp, with_case=True):
        sp.add_argument("--work")
        sp.add_argument("--input")
        sp.add_argument("--output")
        if with_case:
            sp.add_argument("--case")
            sp.add_argument("--task")
        else:
            sp.add_argument("--case-file", dest="case_file")
            sp.add_argument("--task-file", dest="task_file")

    add_common(sub.add_parser("bootstrap", help="Initialize state.json and schema-valid partial result.json"))

    inv_p = sub.add_parser("inventory", help="Scan $I feeds, history snapshots, and policy docs")
    add_common(inv_p)
    inv_p.add_argument("--bootstrap", action="store_true")
    inv_p.add_argument("--stdlib-only", action="store_true")
    inv_p.add_argument("--exclude", nargs="*")

    ins_p = sub.add_parser("inspect", help="Bounded (<=3200 chars) paginated inspector")
    add_common(ins_p, with_case=False)
    for flag in (
        "summary", "list", "snapshot", "clusters", "ref-graph", "faults",
        "include-references", "case", "task", "contract", "state",
        "skeleton-hints", "plan", "payload", "report", "regex",
    ):
        ins_p.add_argument("--" + flag, dest=flag.replace("-", "_"), action="store_true")
    for opt in ("feed", "record", "search", "cursor"):
        ins_p.add_argument("--" + opt)
    ins_p.add_argument("--offset", type=int, default=0)
    ins_p.add_argument("--limit", type=int, default=20)
    ins_p.add_argument("--max-chars", type=int, default=HARD_MAX_CHARS)

    pl_p = sub.add_parser("plan", help="Emit pre-filled skeletons or validate & lock watch plan")
    add_common(pl_p)
    pl_p.add_argument("--emit-skeleton", action="store_true")
    pl_p.add_argument("--plan")
    pl_p.add_argument("--reuse-plan", action="store_true")

    ex_p = sub.add_parser("execute", help="Run delta dedup, lifecycle classification, rollback verify, and pre-fill payload")
    add_common(ex_p)
    ex_p.add_argument("--plan")
    ex_p.add_argument("--rollback-verify", action="store_true")
    ex_p.add_argument("--resume-from")
    ex_p.add_argument("--rollback-to")
    ex_p.add_argument("--stdlib-only", action="store_true")

    rec_p = sub.add_parser("reconcile", help="Reconcile alerts, claims, answers, and prose numbers")
    add_common(rec_p)
    rec_p.add_argument("--scaffold-draft", action="store_true")
    rec_p.add_argument("--payload")
    rec_p.add_argument("--draft-report")

    cmp_p = sub.add_parser("compile", help="Render 0-dump report.md, projected result.json, CSVs, and brief")
    add_common(cmp_p)
    cmp_p.add_argument("--draft-report")
    cmp_p.add_argument("--projection", help="Optional JSON or path mapping {field: $.source_path}; NOT payload JSON")
    cmp_p.add_argument("--append-missing-claims", action="store_true")
    cmp_p.add_argument("--no-append-missing-claims", action="store_true")

    add_common(sub.add_parser("audit", help="Run 8 consistency gates and sync complete state & brief"))
    add_common(sub.add_parser("status", help="Show single-screen bounded state and next_cmd"))

    ra_p = sub.add_parser("run-auto", help="Run or resume full pipeline end to end")
    add_common(ra_p)
    ra_p.add_argument("--plan")
    ra_p.add_argument("--payload")
    ra_p.add_argument("--draft-report")
    ra_p.add_argument("--projection")
    ra_p.add_argument("--resume-from")
    ra_p.add_argument("--stdlib-only", action="store_true")
    return p


COMMANDS = {
    "bootstrap": cmd_bootstrap,
    "inventory": cmd_inventory,
    "inspect": cmd_inspect,
    "plan": cmd_plan,
    "execute": cmd_execute,
    "reconcile": cmd_reconcile,
    "compile": cmd_compile,
    "audit": cmd_audit,
    "status": cmd_status,
    "run-auto": cmd_run_auto,
}


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        ctx = _resolve_context(args)
    except Exception as exc:
        acc = ErrorAccumulator("init")
        acc.add("INIT_ERROR", str(exc), path="$", fix_hint="Ensure disjoint --work/--input/--output paths.")
        print(acc.to_bounded_text(HARD_MAX_CHARS))
        return 2
    if getattr(args, "stdlib_only", False):
        ENV["STDLIB_ONLY"] = "1"
    try:
        return COMMANDS[args.cmd](ctx, args)
    except Exception as exc:
        acc = ErrorAccumulator(args.cmd)
        acc.add("RUNTIME_ERROR", f"{type(exc).__name__}: {str(exc)[:300]}", path="$", fix_hint="Inspect $W/state.json and partial_diagnostics.json.")
        return _fail(ctx, args.cmd, acc, entry_cmd("status"), getattr(args, "quiet", False))


if __name__ == "__main__":
    raise SystemExit(main())
