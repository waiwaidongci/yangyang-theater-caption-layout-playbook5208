# 剧院座椅字幕屏换语操作指南的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`find-caption-control-playbook` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `open-evidence-shelf` | `clock` |
| 2 | `register-audience` | `epoch` |
| 3 | `stage-caption-guide-layouts` | `accepted`、`rejected` |
| 4 | `stage-caption-guide-layouts` | `replayed` |
| 5 | `publish-caption-guide-layouts` | `generation` |
| 6 | `find-caption-control-playbook` | `decision`、`edition` |
| 7 | `open-caption-layout-file` | `turn`、`decision` |
| 8 | `prepare-evidence-copy` | `status` |
| 9 | `issue-evidence-copy` | `status` |
| 10 | `stage-caption-guide-layouts` | `accepted` |
| 11 | `find-caption-control-playbook` | `decision`、`generation` |
| 12 | `publish-caption-guide-layouts` | `generation` |
| 13 | `read-current-evidence` | `changed`、`decision` |
| 14 | `issue-evidence-copy` | HTTP 410 |
| 15 | `refine-evidence-question` | `turn` |
| 16 | `revoke-audience` | `epoch` |
| 17 | `read-current-evidence` | HTTP 403 |
