# 中文导读：生产 DeerMem 可移植核心，算法保持原样；从上层 local.py 和讲义进入阅读。
# 本文件由 scripts/sync_deermem.py 生成；功能修改应先核对生产源，再更新快照。
"""DeerMem functional core: storage / queue / updater / prompt / message_processing.

Internal modules import each other via
``deerflow.agents.memory.backends.deermem.deermem.core.<module>``.
"""
