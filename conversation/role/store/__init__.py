"""记录存储能力包：接口从 role/protocols.py 导入，实现按子模块显式装配。

record_store 提供通用 seq/kind/data 存储；role_store 在其上负责角色记录的
编码、首次打开、重放与历史重建。调用方应显式从对应子模块导入具体实现。
"""
