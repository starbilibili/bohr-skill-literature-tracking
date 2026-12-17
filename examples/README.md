# 合成演练

从包根运行以下命令。每次创建独立临时目录，结束时自动清理。

~~~sh
python3 -B examples/run_minimal_demo.py
python3 -B examples/run_minimal_demo.py --stdlib-only
~~~

minimal_case 是虚构的本地来源，minimal_case_replay.json 仅供演练语义输入格式。
预期 10 条原始记录、8 篇、5 条拟提醒和 1 条待审。历史重复和范围外各 1 条。
本地导入状态中的限流已经恢复。未恢复的故障需要披露并保持 partial。
sample_outputs 仅为部分字段示意。正式运行须按实际证据重写计划和理由。
演练同时验证八道门禁、水位回滚与独立复算。指纹覆盖结果、差分和下一水位，排除运行时间与临时路径。
