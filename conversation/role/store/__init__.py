"""记录存储能力包：接口从 role/protocols.py 导入，实现按子模块显式装配。

record_store 提供通用 seq/kind/data 存储（内存、JSONL 提交标记、SQLite WAL）；
role_store 在其上负责角色记录的编码、首次打开、重放与增量检查点。调用方应
显式从对应子模块导入具体实现。
"""
