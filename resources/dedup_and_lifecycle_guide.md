# 从原始记录到提醒

逐条检查 raw_record_id 对应的行和资产 ID。规范编号仅在本批有效。
DOI 忽略前缀和尾标点，arXiv 去掉版本用于关联、保留版本用于差分。PMID 与 PMCID 分域。
显式出版、撤稿和修订关系优先于标题。弱匹配用去重音标题、词集交并比至少 0.92、作者姓氏交集和两年内的年份。
两个明确不同的 DOI 不凭标题归并。重名、缺年或缺作者时倾向分开。检查 title_collision_distinct_works。
引用图的边只说明本地材料中的关系，不证明已读被引论文，不能把参考文献当作主文献的证据。

|原因码|行动|
|-|-|
|RETRACTION_BYPASS|已有历史也检查新撤稿，曾警示则静默|
|JOURNAL_UPGRADE|串联预印本与正式版|
|VERSION_CHANGED|版本递增或独立勘误，保留字段引句|
|SEEN_UNCHANGED|历史未变，抑制|
|SCOPE_OR_WINDOW|主题或时间不符，过滤|
|CLOCK_NEW|当前窗口发表，核对索引或单独发表时钟|
|CLOCK_LAGGED_BACKFILL|旧文新入库或落在回溯窗|
|DATE_UNCERTAIN|日期不足，单列待审|

同批多条仅选一个代表，其余计入合并数。破损且无标识与标题的行留在拒收账。
复核时按 merged_raw_ids 追到 feed_chunks.jsonl。版本信息用原字段引句，核对历史版本和更新方向。
