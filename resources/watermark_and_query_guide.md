# 订阅与水位

新增订阅时记录主题、词表、允许的来源、窗口和运行周期。暂停时保留上次确认水位，恢复时从该点补查。
用 inspect_watch_feeds.py --snapshot 查看上次输入。用 --faults 核查未完成页。用 --search 记录检索与迭代路径。
把补充查询及筛选变化写进 draft.md，涉及工单问题时逐项附 answers。
布尔短语用双引号，优先级依次为 NOT、AND、OR。文献匹配范围为标题、摘要和关键词。
主题包含与排除说明用于审计，执行时把限制明确写入 boolean_query 和 exclusion_terms。无法词面表示的限制交人工复核。

UTC 默认 [start, end]。也可在工单许可时设 [start,end) 或 closed_open_with_snapshot_dedup。
相邻窗口共享边界时依赖历史键防重。日期值按 UTC 零时，时间戳按偏移换算。只有年份时不补月份和日期。
主时钟 indexed_date 表示看到记录的时点，published_date 表示发表时点。
例如 3 月 1 日起追踪，回看 14 天，则 2 月 15 日入库的旧论文也可进入补回。已推送项先检查撤稿与修订。
没有基线时显式使用 cold_start_initial_snapshot，所有分类仅表示初次盘点。

失败后先保留原始快照与结果。获准补交材料后按原窗复算，使用 retry_idempotency_key 识别同批重试。
不同批次可能重排规范编号，应以确认水位及强标识核对。上游可按配置退避，工具不会自行发请求。
验收后把 next_watermark_snapshot.json 作为下次 previous_snapshot.json，替换旧副本。回滚用保存的上一份原件。
--rollback-verify 在临时目录校验原件字节及还原后的差分结果，不修改真实水位。
