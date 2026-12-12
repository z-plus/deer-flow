---
name: study-notes
description: 将学习内容整理成先讲模块设计、再讲调用流程和重点代码的复习笔记。
allowed-tools: [read_file, write_file, str_replace]
---

# 复习笔记

1. 先解释模块解决什么问题、职责如何划分。
2. 按真实入口描述调用流程，不猜测未提供的代码。
3. 说明重点代码及边界、异常与取消行为。
4. 需要输出模板时，读取同目录 references/template.md。
5. 用户要求保存时，用 write_file 写入 /mnt/user-data/outputs；已有文件先读再改。

本文是工作流程说明，不授予命令执行或越界读取权限。
