"""共享工作簿错误类型。"""


class WorkbookArtifactError(ValueError):
    """The workbook file cannot be read or lacks required sheets."""


PB_SHEET_ORDER = ["总结", "主营业务拆分", "收入预测", "权益预测", "相对估值预测", "历史财务数据"]
