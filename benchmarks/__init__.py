"""公认高难 Web Agent 基准适配层（WebShop NeurIPS 2022 + Agentic RL 兼容环境）。"""

from benchmarks.webshop_reward import WebShopRewardBreakdown, compute_webshop_reward

__all__ = ["WebShopRewardBreakdown", "compute_webshop_reward"]
