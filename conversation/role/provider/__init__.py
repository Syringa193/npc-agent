"""Provider 能力包：接口从 role/protocols.py 导入，实现按子模块显式装配。

`openai.py` 负责 OpenAI 形式请求，`retry.py` 负责调用失败分类与退避，
`model_routing.py` 负责按模型名选择 provider，`capabilities.py` 负责按能力
收敛请求，`fallback.py` 负责按顺序切换 provider；具体实例由组合根注入。
"""
