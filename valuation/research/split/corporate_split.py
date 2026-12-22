"""普通企业分部、父子关系与残差。拆分过程仍由 split 包里的原模块执行。"""
from valuation.research.split.split_plan import (
    is_residual_name,
    read_annual_parent_mapping,
    validate_split_plan,
)

__all__ = ["is_residual_name", "read_annual_parent_mapping", "validate_split_plan"]
