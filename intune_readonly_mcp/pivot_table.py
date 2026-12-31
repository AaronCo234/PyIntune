from openpyxl.pivot.cache import CacheDefinition, CacheField, CacheSource, SharedItems, WorksheetSource
from openpyxl.pivot.record import RecordList
from openpyxl.pivot.table import DataField, FieldItem, Location, PageField, PivotField, PivotTableStyle, RowColField, RowColItem, TableDefinition
from openpyxl.utils import get_column_letter

VALUES_FIELD = -2


def pivot_table(
    number: int, name: str, sheet: str, columns: list[str], row_count: int, down: list[str], across: list[str], filters: list[str],
    values: list[tuple[str, str, str]],
) -> TableDefinition:
    """Defines an Excel PivotTable over a data sheet; Excel works out the figures when the workbook opens."""
    source = WorksheetSource(ref=f"A1:{get_column_letter(len(columns))}{row_count + 1}", sheet=sheet)
    cache = CacheDefinition(
        cacheSource=CacheSource(type="worksheet", worksheetSource=source), refreshOnLoad=True, saveData=False, createdVersion=6, refreshedVersion=6,
        minRefreshableVersion=3, recordCount=0, cacheFields=[CacheField(name=column, numFmtId=0, sharedItems=SharedItems()) for column in columns],
    )
    cache.records = RecordList()
    axes = dict.fromkeys(down, "axisRow") | dict.fromkeys(across, "axisCol") | dict.fromkeys(filters, "axisPage")
    counted = {column for column, _, _ in values}
    fields = [
        PivotField(axis=axes.get(column), items=[FieldItem(t="default")] if column in axes else (), showAll=False, dataField=column in counted or None)
        for column in columns
    ]
    top = 3 + len(filters)
    across_fields = [RowColField(x=columns.index(column)) for column in across] + [RowColField(x=VALUES_FIELD)] * (len(values) > 1)
    table = TableDefinition(
        name=name, cacheId=number, dataCaption="Values", applyWidthHeightFormats=True, updatedVersion=6, minRefreshableVersion=3,
        createdVersion=6, useAutoFormatting=True, itemPrintTitles=True, indent=0, outline=True, outlineData=True, multipleFieldFilters=False,
        location=Location(
            ref=f"A{top}:{get_column_letter(1 + len(values))}{top + 2}", firstHeaderRow=1, firstDataRow=2 if across else 1, firstDataCol=1,
            rowPageCount=len(filters) or None, colPageCount=1 if filters else None,
        ),
        pivotFields=fields, rowFields=[RowColField(x=columns.index(column)) for column in down], rowItems=[RowColItem(t="grand")],
        colFields=across_fields, colItems=[RowColItem(i=index) for index in range(len(values))],
        pageFields=[PageField(fld=columns.index(column), hier=-1) for column in filters],
        dataFields=[DataField(name=shown, fld=columns.index(column), subtotal=function, baseField=0, baseItem=0) for column, function, shown in values],
        pivotTableStyleInfo=PivotTableStyle(name="PivotStyleLight16", showRowHeaders=True, showColHeaders=True, showRowStripes=False, showColStripes=False, showLastColumn=True),
    )
    table.cache = cache
    return table
