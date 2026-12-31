import zipfile
from datetime import UTC, datetime, timedelta

import pytest
from openpyxl import load_workbook


@pytest.fixture
def process(call):
    call.local.joinpath("pcs.csv").write_text("Name,Site,Cost,Bought,Extra\nA,X,10,2024-01-01,1\nB,Y,\"1,200.50\",2024-01-31,2\nC,X,n/a,,3\nD,x,5,2024-03-01,0\nA,Y,7,2024-01-02,0\n")
    call.local.joinpath("sites.csv").write_text("Code,City,Cost\nX,Oslo,1\nX,Bergen,2\n")

    def run(*steps, **more):
        inputs = [{"name": "pcs", "path": str(call.local / "pcs.csv")}, {"name": "sites", "path": str(call.local / "sites.csv")}]
        return call("process_local_files", inputs=inputs, steps=list(steps), **more)

    run.error = lambda *steps: call.error("process_local_files", inputs=[{"name": "pcs", "path": str(call.local / "pcs.csv")}], steps=list(steps))
    return run


def column(answer, name):
    return [row[name] for row in answer["rows"]]


@pytest.mark.parametrize(("step", "expected"), [
    ({"op": "filter", "where": [{"column": "Site", "value": "X"}]}, ["A", "C", "D"]),
    ({"op": "filter", "where": [{"column": "Name", "value": "B"}, {"column": "Cost", "op": "lt", "value": 6}], "mode": "any"}, ["B", "D"]),
    ({"op": "sort", "by": [{"column": "Site", "direction": "desc"}, {"column": "Name"}]}, ["A", "B", "A", "C", "D"]),
    ({"op": "unique", "by": ["Name"]}, ["A", "B", "C", "D"]),
    ({"op": "top", "count": 1, "group_by": ["Site"]}, ["A", "B"]),
    ({"op": "append", "with": "pcs"}, ["A", "B", "C", "D", "A"] * 2),
    ({"op": "join", "with": "sites", "on": "Site", "right_on": "Code", "type": "anti"}, ["B", "A"]),
    ({"op": "join", "with": "sites", "on": "Site", "right_on": "Code", "type": "inner"}, ["A", "C", "D"]),
    ({"op": "join", "with": "sites", "on": "Site", "right_on": "Code", "match": "all"}, ["A", "A", "B", "C", "C", "D", "D", "A"]),
])
def test_row_steps(process, step, expected):
    assert column(process(step), "Name") == expected


def test_column_steps(process):
    answer = process({"op": "rename", "column": "Name", "to": "PC"}, {"op": "exclude", "columns": ["Cost"]}, {"op": "select", "columns": ["Site", "PC"]})
    assert list(answer["rows"][0]) == ["Site", "PC"]


def test_join_keeps_both_columns_with_the_same_name(process):
    answer = process({"op": "join", "with": "sites", "on": "Site", "right_on": "Code"})
    assert (answer["rows"][0]["Cost"], answer["rows"][0]["Cost_sites"], answer["rows"][1]["City"]) == ("10", "1", "")


@pytest.mark.parametrize(("fields", "expected"), [
    ({"kind": "extract", "column": "Bought", "pattern": r"\d+-(\d+)"}, ["01", "01", "", "03", "01"]),
    ({"kind": "concat", "columns": ["Name", "Bought"], "separator": "/"}, ["A/2024-01-01", "B/2024-01-31", "C", "D/2024-03-01", "A/2024-01-02"]),
    ({"kind": "map", "column": "Site", "values": {"x": "North"}, "unmatched": "default", "default": "?"}, ["North", "?", "North", "North", "?"]),
    ({"kind": "map", "column": "Site", "values": {"x": "North"}}, ["North", "Y", "North", "North", "Y"]),
    ({"kind": "flag", "where": [{"column": "Cost", "op": "gt", "value": 6}]}, ["Yes", "Yes", "No", "No", "Yes"]),
    ({"kind": "difference", "left": "Cost", "right": "Extra"}, [9, 1198.5, "", 5, 7]),
    ({"kind": "constant", "value": 3}, [3] * 5),
    ({"kind": "copy", "column": "Site"}, ["X", "Y", "X", "x", "Y"]),
])
def test_derived_columns(process, fields, expected):
    assert column(process({"op": "derive", "as": "New", **fields}), "New") == expected


def test_dates_are_counted_in_days(call):
    recent = (datetime.now(UTC) - timedelta(days=3, hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    call.local.joinpath("d.csv").write_text(f"a,b\n{recent},2024-01-01\n45292,45302\n")
    answer = call("process_local_files", inputs=[{"name": "d", "path": str(call.local / "d.csv")}], steps=[
        {"op": "derive", "as": "age", "kind": "days_since", "column": "a"}, {"op": "derive", "as": "span", "kind": "days_between", "from": "a", "to": "b"},
    ])
    assert answer["rows"][0]["age"] == 3
    assert answer["rows"][1]["span"] == 10


def test_groups_ignore_case_and_report_values_that_are_not_numbers(process):
    answer = process({"op": "group", "by": ["Site"], "into": "totals", "aggregates": [
        {"fn": "count", "as": "n"}, {"fn": "sum", "column": "Cost", "as": "sum"}, {"fn": "average", "column": "Cost", "as": "avg"},
        {"fn": "count_distinct", "column": "Name", "as": "names"}, {"fn": "count_nonempty", "column": "Bought", "as": "dated"},
        {"fn": "min", "column": "Bought", "as": "first"}, {"fn": "max", "column": "Bought", "as": "last"}, {"fn": "first", "column": "Name", "as": "top"},
    ]}, {"op": "output", "tab": "Totals"})
    assert answer["rows"] == [
        {"Site": "X", "n": 3, "sum": 15, "avg": 7.5, "names": 3, "dated": 2, "first": "2024-01-01", "last": "2024-03-01", "top": "A"},
        {"Site": "Y", "n": 2, "sum": 1207.5, "avg": 603.75, "names": 2, "dated": 2, "first": "2024-01-02", "last": "2024-01-31", "top": "B"},
    ]
    assert "1 values in 'Cost' are not numbers" in answer["notes"][0]


def test_pivot_writes_a_real_pivottable_over_numbers(process):
    values = [{"column": "Cost", "fn": "sum"}, {"column": "Name"}]
    answer = process({"op": "pivot", "rows": ["Site"], "columns": ["Name"], "filters": ["Bought"], "values": values}, show="Data")
    workbook = load_workbook(answer["file"])
    assert workbook["Data"]["C3"].value == 1200.5
    pivot = workbook["Pivot"]._pivots[0]
    assert ([field.x for field in pivot.rowFields], [field.x for field in pivot.colFields], [field.fld for field in pivot.pageFields]) == ([1], [0, -2], [3])
    assert [(field.fld, field.subtotal) for field in pivot.dataFields] == [(2, "sum"), (0, "count")]
    figures = process({"op": "pivot", "rows": ["Site"], "values": values}, show="Pivot")["rows"]
    assert figures == [{"Site": "X", "sum of Cost": 15, "count of Name": 3}, {"Site": "Y", "sum of Cost": 1207.5, "count of Name": 2}]
    assert len(workbook["Pivot"]._pivots) == 1


def test_large_tabs_become_csv_files(process, monkeypatch):
    monkeypatch.setattr("intune_readonly_mcp.steps.CSV_ABOVE_ROWS", 4)
    answer = process({"op": "output", "tab": "All"}, {"op": "top", "count": 2}, {"op": "output", "tab": "Few"})
    assert [file.rsplit(".", 1)[-1] for file in answer["facts"]["files"]] == ["xlsx", "csv"]
    assert load_workbook(answer["facts"]["files"][0]).sheetnames == ["Few"]
    assert len(open(answer["facts"]["files"][1], encoding="utf-8-sig").readlines()) == 6


@pytest.mark.parametrize(("step", "message"), [
    ({"op": "filter", "where": [{"column": "Nope", "value": 1}]}, "no column 'Nope'"),
    ({"op": "sort", "table": "nope", "by": [{"column": "Name"}]}, "no table 'nope'"),
    ({"op": "derive", "as": "x", "kind": "extract", "column": "Name"}, "needs pattern"),
    ({"op": "pivot", "rows": ["Site"], "columns": ["Site"], "values": [{"column": "Cost"}]}, "only once"),
    ({"op": "rename", "column": "Name", "to": "Site"}, "already"),
    ({"op": "explode"}, "op"),
])
def test_wrong_steps_are_explained(process, step, message):
    assert message in process.error(step)


def test_all_matching_files_are_combined(call):
    for name in ("a", "b"):
        call.local.joinpath(f"{name}.csv").write_text(f"v\n{name}\n")
    answer = call("process_local_files", inputs=[{"name": "all", "folder": str(call.local), "pattern": "*.csv", "select": "all"}], steps=[{"op": "sort", "by": [{"column": "v"}]}])
    assert answer["rows"] == [{"v": "a", "SourceFile": "a.csv"}, {"v": "b", "SourceFile": "b.csv"}]


def run(call, text, *steps, **more):
    call.local.joinpath("t.csv").write_text(text, encoding="utf-8")
    return call("process_local_files", inputs=[{"name": "t", "path": str(call.local / "t.csv")}], steps=list(steps), **more)


def test_amounts_sort_and_compare_as_numbers_with_blanks_last(call):
    text = 'Cost\n$900\n1000\n"1,200.50"\n""\n5\n'.replace('""\n', '" "\n')
    ordered = run(call, text, {"op": "sort", "by": [{"column": "Cost"}]})
    assert column(ordered, "Cost")[:4] == ["5", "$900", "1000", "1,200.50"]
    result = run(call, "Cost\n$900\n1000\nn/a\n", {"op": "group", "by": [], "aggregates": [{"fn": "max", "column": "Cost", "as": "top"}, {"fn": "min", "column": "Cost", "as": "low"}]})
    assert result["rows"] == [{"top": 1000, "low": 900}]


def test_ascending_dates_put_blanks_last(process):
    assert column(process({"op": "sort", "by": [{"column": "Bought"}]}), "Name") == ["A", "A", "B", "D", "C"]


def test_unreadable_dates_are_counted(call):
    answer = run(call, "When\n1/5/2024 3:45 PM\n2024/01/05\nsoon\n2024\n", {"op": "derive", "as": "Age", "kind": "days_since", "column": "When"})
    assert [value != "" for value in column(answer, "Age")] == [True, True, False, False]
    assert "2 values in 'When' are not dates" in answer["notes"][0]


def test_a_table_with_only_headers_still_works(call):
    call.local.joinpath("none.csv").write_text("Name\n")
    call.local.joinpath("some.csv").write_text("Name\nA\n")
    inputs = [{"name": "some", "path": str(call.local / "some.csv")}, {"name": "none", "path": str(call.local / "none.csv")}]
    answer = call("process_local_files", inputs=inputs, steps=[{"op": "join", "with": "none", "on": "Name", "type": "anti"}])
    assert answer["rows"] == [{"Name": "A"}]
    empty = run(call, "Name,Cost\nA,1\n", {"op": "filter", "where": [{"column": "Name", "value": "Z"}]}, {"op": "sort", "by": [{"column": "Cost"}]})
    assert [cell.value for cell in load_workbook(empty["file"])["Data"][1]] == ["Name", "Cost"]


def test_too_many_files_are_refused_instead_of_dropped(call):
    for number in range(21):
        call.local.joinpath(f"m{number}.csv").write_text("a\n1\n")
    message = call.error("process_local_files", inputs=[{"name": "m", "folder": str(call.local), "pattern": "m*.csv", "select": "all"}], steps=[{"op": "output", "tab": "T"}])
    assert "21 files match" in message


def test_shifted_rows_are_reported(call):
    assert "1 rows have more cells" in run(call, "n,Cost\nA,1,200\nB,5\n", {"op": "output", "tab": "T"})["notes"][0]


@pytest.mark.parametrize("step", [
    {"op": "group", "by": ["n"], "aggregates": [{"fn": "count", "as": "n"}]},
    {"op": "group", "by": [], "aggregates": [{"fn": "count", "as": "x"}, {"fn": "count", "as": "X"}]},
    {"op": "pivot", "rows": ["n"], "values": [{"column": "n", "as": "n"}]},
])
def test_columns_never_overwrite_each_other(call, step):
    call.local.joinpath("t.csv").write_text("n\n1\n")
    assert "two columns named" in call.error("process_local_files", inputs=[{"name": "t", "path": str(call.local / "t.csv")}], steps=[step])


def test_steps_after_the_last_output_are_reported(call):
    answer = run(call, "n\n1\n2\n", {"op": "output", "tab": "T"}, {"op": "top", "count": 1})
    assert "in no tab: top" in answer["notes"][0]


def test_numbers_are_saved_as_numbers_but_codes_stay_text(call):
    sheet = load_workbook(run(call, "Cost,Code,Version\n10,007,1.10\n5,008,1.9\n", {"op": "output", "tab": "T"})["file"])["T"]
    assert [cell.value for cell in sheet[2]] == [10, "007", "1.10"]


def test_the_reply_names_the_files_and_reads_a_lower_header(call):
    call.local.joinpath("t.csv").write_text("My report\nn\n1\n")
    answer = call("process_local_files", inputs=[{"name": "t", "path": str(call.local / "t.csv"), "header_row": 2}], steps=[{"op": "output", "tab": "T"}])
    assert answer["rows"] == [{"n": "1"}]
    assert answer["facts"]["inputFiles"]["t"][0].startswith("t.csv (")


def test_growing_cells_are_stopped(call):
    double = {"op": "derive", "as": "a", "kind": "concat", "columns": ["a", "a"]}
    call.local.joinpath("t.csv").write_text("a\n" + "x" * 1000 + "\n")
    assert "longer than an Excel cell" in call.error("process_local_files", inputs=[{"name": "t", "path": str(call.local / "t.csv")}], steps=[double] * 8)


def test_versions_are_compared_by_their_parts(call):
    largest = {"op": "group", "by": [], "aggregates": [{"fn": "max", "column": "Version", "as": "top"}, {"fn": "min", "column": "Version", "as": "low"}]}
    answer = run(call, "Version\n1.9\n1.10\nn/a\n", largest)
    assert answer["rows"] == [{"top": "1.10", "low": "1.9"}]
    assert "1 values in 'Version' are not versions" in str(answer["notes"])
    ordered = run(call, "Version\n131.0\n140\n9.1\n", {"op": "sort", "by": [{"column": "Version", "direction": "desc"}]})
    assert column(ordered, "Version") == ["140", "131.0", "9.1"]


def test_build_numbers_keep_their_zeros(call):
    answer = run(call, "OS build,Cost\n26100.10,1.50\n26100.1,2\n", {"op": "output", "tab": "T"})
    assert [[cell.value for cell in row] for row in load_workbook(answer["file"])["T"].iter_rows(min_row=2)] == [["26100.10", 1.5], ["26100.1", 2]]


def test_values_that_cannot_be_compared_are_counted(call):
    where = [{"column": "Seen", "op": "lt", "value": "2024-06-01"}]
    answer = run(call, "Seen\n2024-01-01\n31/01/2023\nsoon\n", {"op": "filter", "where": where})
    assert answer["total"] == 1 and "2 values in 'Seen' cannot be compared" in str(answer["notes"])


def test_the_reply_names_the_file_of_the_shown_tab(process, monkeypatch):
    monkeypatch.setattr("intune_readonly_mcp.steps.CSV_ABOVE_ROWS", 2)
    answer = process({"op": "output", "tab": "All"}, {"op": "top", "count": 1}, {"op": "output", "tab": "Few"})
    assert answer["file"].endswith(".csv") and len(answer["facts"]["files"]) == 2


def test_changes_to_a_table_that_is_never_written_are_reported(call):
    call.local.joinpath("a.csv").write_text("n\n1\n2\n")
    inputs = [{"name": name, "path": str(call.local / "a.csv")} for name in ("a", "b")]
    steps = [{"op": "top", "count": 1, "table": "a"}, {"op": "output", "tab": "T", "table": "b"}]
    assert "in no tab: top" in str(call("process_local_files", inputs=inputs, steps=steps)["notes"])
    steps = [{"op": "top", "count": 1, "table": "a"}, {"op": "append", "with": "a", "table": "b"}, {"op": "output", "tab": "T"}]
    assert "in no tab" not in str(call("process_local_files", inputs=inputs, steps=steps)["notes"])


def test_result_files_keep_their_values_and_blank_rows(call):
    call.local.joinpath("a.csv").write_text('n,k\n"@x",\n"",\n"-",\n"+47 22",\n')
    first = call("process_local_files", inputs=[{"name": "t", "path": str(call.local / "a.csv")}], steps=[{"op": "output", "tab": "T"}])
    saved = call("query_result_file", file=first["file"], options={"columns": ["n"], "save_file": True, "format": "csv", "file_label": "Password policy"})["file"]
    again = call("process_local_files", inputs=[{"name": "t", "path": saved}], steps=[{"op": "output", "tab": "T"}, {"op": "output", "tab": "U"}])
    assert column(again, "n") == ["@x", "-", "+47 22"]
    call.output.joinpath("IntuneMCP_x.csv").write_text('"n"\n"a"\n""\n""\n')
    assert call("query_result_file", file="IntuneMCP_x.csv")["total"] == 3
    assert "only the tab 'T' was read. Other tabs: U" in str(call("query_result_file", file=again["file"])["notes"])


def test_cut_cells_are_reported(call):
    answer = run(call, "n\n" + "x" * 40_000 + "\n", {"op": "output", "tab": "T"})
    assert "cut in the .xlsx file" in str(answer["notes"])


def test_the_separator_comes_from_the_header_row(call):
    call.local.joinpath("a.csv").write_text("My report, draft\na;b\n1;2\n")
    inputs = [{"name": "t", "path": str(call.local / "a.csv"), "header_row": 2}]
    assert call("process_local_files", inputs=inputs, steps=[{"op": "output", "tab": "T"}])["rows"] == [{"a": "1", "b": "2"}]


def test_counts_of_tenant_data_are_hidden_and_labelled(call):
    call.output.mkdir()
    file = call.output / "IntuneMCP_graph_Tenant_list-devices_x.csv"
    file.write_text("d\n" + "a\n" * 3 + "b\n" * 20 + "c\n" * 30)
    steps = [{"op": "group", "by": ["d"], "aggregates": [{"fn": "count", "as": "n"}]}, {"op": "output", "tab": "T"}]
    answer = call("process_local_files", inputs=[{"name": "t", "path": str(file)}], steps=steps)
    assert (answer["source"], column(answer, "n")) == ("graph", ["fewer than 10", "hidden", 30])
    assert "Small counts" in str(answer["notes"])
    call.environment = {"INTUNE_MCP_HIDE_COUNTS_UNDER": "0"}
    assert column(call("process_local_files", inputs=[{"name": "t", "path": str(file)}], steps=steps), "n") == [3, 20, 30]


def test_too_many_cells_are_refused(process, monkeypatch):
    monkeypatch.setattr("intune_readonly_mcp.steps.CELLS_IN_MEMORY", 3)
    with pytest.raises(AssertionError, match="more than 3 cells"):
        process({"op": "output", "tab": "T"})


def test_renamed_counts_stay_hidden(call):
    call.output.mkdir()
    file = call.output / "IntuneMCP_graph_Tenant_list-devices_x.csv"
    file.write_text("d\n" + "a\n" * 3)
    group = {"op": "group", "by": ["d"], "aggregates": [{"fn": "count", "as": "n"}]}
    steps = [group, {"op": "rename", "column": "n", "to": "k"}, {"op": "derive", "as": "c", "kind": "copy", "column": "k"}]
    assert call("process_local_files", inputs=[{"name": "t", "path": str(file)}], steps=steps)["rows"] == [{"d": "a", "k": "fewer than 10", "c": "fewer than 10"}]


def test_very_long_numbers_are_text(call):
    group = {"op": "group", "by": [], "aggregates": [{"fn": "sum", "column": "n", "as": "s"}]}
    answer = run(call, "n\n1.5\n" + "9" * 5000 + "\n", group)
    assert answer["rows"] == [{"s": 1.5}] and "1 values in 'n' are not numbers" in str(answer["notes"])


def test_an_error_does_not_list_endless_columns(call):
    call.local.joinpath("t.csv").write_text(",".join(f"column{number}" for number in range(5000)) + "\n1\n")
    message = call.error("process_local_files", inputs=[{"name": "t", "path": str(call.local / "t.csv")}], steps=[{"op": "select", "columns": ["x"]}])
    assert "no column 'x'" in message and len(message) < 3000


def test_formulas_are_checked_in_every_sheet_part(call):
    with zipfile.ZipFile(call.local / "a.xlsx", "w") as package:
        package.writestr("xl/worksheets/data1.xml", '<c r="B2"><f>1+1</f></c>')
    assert "never calculated" in call.error("process_local_files", inputs=[{"name": "t", "path": str(call.local / "a.xlsx")}], steps=[{"op": "output", "tab": "T"}])
