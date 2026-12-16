# 文献订阅与增量追踪 1.0

在提交包根目录执行 `python3 -B examples/run_minimal_demo.py`。
使用 Python 3.9+，无需安装依赖或联网。全部词表、脚本和示例随包提供。
标准库支持常用 PDF 文本流。默认模式还依次尝试可用的 fitz、pdftotext、pypdf、pdfminer、pdfplumber。
读取范围限于用户授权的本地材料。默认与纯标准库模式的合成样例应同指纹。不同 PDF 提取器的排版与字符覆盖可能不同。

## 实际调用

按 SKILL.md 分步执行。以下命令使用独立工作区。每一步成功后再进入下一步。

~~~sh
S=$PWD
I=/input
W=/app/work
O=/app/output
B=$S/scripts
C=$I/case.json
python3 -B "$B/watch_inventory.py" --input "$I" --work "$W" --output "$O" --case "$C"
python3 -B "$B/inspect_watch_feeds.py" --work "$W" --list
# 根据工单和正文锚点按 schemas/watch_plan.schema.json 写入工作区
python3 -B "$B/watermark_and_query_auditor.py" --work "$W" --plan "$W/watch_plan.json"
python3 -B "$B/delta_dedup_and_lifecycle.py" --work "$W"
python3 -B "$B/delta_dedup_and_lifecycle.py" --work "$W" --rollback-verify
# 根据聚类和本地引句写入 alert_payload.json、draft.md
python3 -B "$B/alert_and_evidence_reconciler.py" --work "$W" --payload "$W/alert_payload.json"
python3 -B "$B/contract_compiler.py" --work "$W" --output "$O" --case "$C" --append-missing-claims
python3 -B "$B/consistency_auditor.py" --work "$W" --output "$O" --case "$C"
python3 -B "$O/repro_watch_run.py"
~~~

三个目录必须分离。每次在空工作区开始，输入只读。用 --stdlib-only 关闭可选后端。
维护时修改 config 中的 JSON 子集规则后，重做规则审计和后续步骤。禁止直接改锁。
配置变化须重跑 `python3 -B scripts/self_check.py`。公开发布前另以 --strict-github 检查链接格式，实际可见性需匿名访问确认。

## 交付与故障定位

|文件|用途|
|-|-|
|result.json|保留 case_id 和原契约。封闭契约的额外信息见报告与台账|
|report.md|七节追踪报告与证据链|
|incremental_alerts_table.csv|分级提醒与待审记录，待审不计作推送|
|dedup_and_lifecycle_audit.csv|逐条追溯归并、抑制与拒收原因|
|tool_trace.json|本地命令、时间及输入输出摘要|
|final_reply_brief.md|可直接引用的边界与路径|
|repro_watch_run.py|独立复算规范化、聚类、差分与水位，含本批数据，按原件权限范围保管|
|next_watermark_snapshot.json|拟推进水位，确认投递和遗漏处理后才用于下窗|

退出 2 时从工作区 *_issues.json 或 gate_report.json 查首个失败阶段，修正计划或语义输入后重新执行下游。
退出 0 仍需看状态。遇到来源障碍，先补交授权快照并重跑原窗口，避免跨过未处理页。
不自动调度、发信、全文解读或生成综述。实际投递、周期与暂停由调用方控制。
按 resources 下的说明复核水位、去重与写作范围。示例仅说明接口。
