import os
import subprocess
import time
import zipfile
from datetime import datetime

import pytest
from openpyxl import Workbook

from conftest import SAMPLE_FILES
from intune_readonly_mcp.result_files import write_csv


def test_no_folder_lists_what_is_allowed(call):
    assert [row["path"] for row in call("list_local_files")["rows"]] == [SAMPLE_FILES, str(call.local)]


@pytest.mark.parametrize("path", ["C:\\Windows\\win.ini", "{local}\\..\\outside.txt", "\\\\server\\share\\a.txt", "{local}2\\a.txt", "//?/C:/Windows/win.ini", "\\/server/share/a", "/\\server/share/a", "\\??\\UNC\\server\\share\\a", "\\??\\C:\\a", "a.txt"])
def test_nothing_outside_the_allowed_folders_is_read(call, path):
    (call.folder / "outside.txt").write_text("private")
    message = call.error("read_local_file", path=path.replace("{local}", str(call.local)))
    assert "Only these folders" in message or "not allowed" in message


def test_a_link_cannot_lead_outside(call):
    outside = call.folder / "outside"
    outside.mkdir()
    (outside / "a.txt").write_text("private")
    subprocess.run(["cmd", "/c", "mklink", "/J", str(call.local / "link"), str(outside)], check=True, capture_output=True)
    assert "Only these folders" in call.error("read_local_file", path=str(call.local / "link" / "a.txt"))
    assert call("list_local_files", folder=str(call.local), recurse=True)["rows"] == []


@pytest.mark.parametrize("name", [".ssh/config", "id_rsa", "server.pem", "passwords.txt", ".env", "Login Data", ".aws/credentials", "x.kdbx", "prod.env", "unattend.xml", "a.p8"])
def test_credential_files_are_hidden_and_refused(call, name):
    file = call.local / name
    file.parent.mkdir(exist_ok=True)
    file.write_text("private")
    assert "credentials" in call.error("read_local_file", path=str(file))
    assert call("list_local_files", folder=str(call.local), recurse=True)["rows"] == []


def test_the_stream_of_a_file_is_refused(call):
    (call.local / "a.txt").write_text("x")
    assert call.raw("read_local_file", path=str(call.local / "a.txt") + ":hidden").is_error


def test_text_is_read_in_pages_and_from_the_end(call):
    file = call.local / "a.log"
    file.write_text("\n".join(f"line {number}" for number in range(1, 11)))
    first = call("read_local_file", path=str(file), max_lines=4)["result"][0]
    assert (first["text"].splitlines()[-1], first["nextStartLine"]) == ("line 4", 5)
    last = call("read_local_file", path=str(file), start_line=5, max_lines=100)["result"][0]
    assert last["text"].startswith("line 5") and not last["moreLines"]
    assert call("read_local_file", path=str(file), tail_lines=2)["result"][0]["text"] == "line 9\nline 10"


def test_utf16_logs_are_readable(call):
    (call.local / "a.log").write_text("héllo", encoding="utf-16")
    assert call("read_local_file", path=str(call.local / "a.log"))["result"][0]["text"] == "héllo"


def test_word_and_excel_files_are_readable(call):
    space = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    with zipfile.ZipFile(call.local / "a.docx", "w") as package:
        package.writestr("word/document.xml", f"<w:document {space}><w:body><w:p><w:r><w:t>Hello</w:t></w:r></w:p></w:body></w:document>")
    assert call("read_local_file", path=str(call.local / "a.docx"))["result"][0]["text"] == "Hello"
    workbook = Workbook()
    workbook.active.append(["Name"])
    for number in range(60):
        workbook.active.append([f"PC{number}"])
    workbook.create_sheet("Other").append(["Second"])
    workbook.save(call.local / "a.xlsx")
    page = call("read_local_file", path=str(call.local / "a.xlsx"))["result"][0]
    assert (len(page["rows"]), page["nextStartLine"], page["sheets"]) == (50, 51, ["Sheet", "Other"])
    rest = call("read_local_file", path=str(call.local / "a.xlsx"), start_line=51)["result"][0]
    assert (rest["rows"][0], len(rest["rows"]), rest["moreRows"]) == ({"Name": "PC50"}, 10, False)


def test_images_come_back_as_images(call):
    (call.local / "a.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(20))
    result = call.raw("read_local_file", path=str(call.local / "a.png"))
    assert not result.is_error
    assert [block.type for block in result.content] == ["text", "image"]


@pytest.mark.parametrize(("name", "content"), [("a.pdf", b"%PDF\0"), ("a.xls", b"\xd0\xcf\x11\xe0\0"), ("a.xlsx", b"broken"), ("a.zip", b"PK\0\0")])
def test_unsupported_files_are_refused_clearly(call, name, content):
    (call.local / name).write_bytes(content)
    assert name in call.error("read_local_file", path=str(call.local / name))


def test_newest_match_of_each_pattern_is_read(call):
    folder = call.local / "Logs1"
    folder.mkdir()
    for age, name in enumerate(("new.log", "old.log")):
        (folder / name).write_text(name)
        os.utime(folder / name, (1_700_000_000 - age * 100,) * 2)
    answer = call("read_latest_local_files", folder=str(call.local), patterns=["*.log", "*.txt"], subfolders=["logs*"])["result"]
    assert answer[0]["text"] == "new.log"
    assert answer[1] == {"pattern": "*.txt", "error": "No file matches."}


def test_environment_variables_are_not_revealed(call, monkeypatch):
    monkeypatch.setenv("MADE_UP_SETTING", "made-up-value")
    assert "made-up-value" not in call.error("read_local_file", path=str(call.local / "%MADE_UP_SETTING%"))


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "cp1252", "utf-16"])
@pytest.mark.parametrize("filler", [0, 1_100_000])
def test_accented_text_survives_every_encoding(call, encoding, filler):
    (call.local / "a.csv").write_text("Name" + "x" * filler + '\n"José"\n', encoding=encoding)
    assert call("read_local_file", path=str(call.local / "a.csv"), tail_lines=1)["result"][0]["rows"][0].popitem()[1] == "José"


@pytest.mark.parametrize("separator", [",", ";", "\t"])
def test_other_separators_and_odd_headers(call, separator):
    (call.local / "a.csv").write_text("\n".join(separator.join(row) for row in (["a", " ", "a", "a_2"], ["1", "2", "3", "4"])))
    assert call("read_local_file", path=str(call.local / "a.csv"))["result"][0]["rows"] == [{"a": "1", "Column2": "2", "a_3": "3", "a_2": "4"}]


def test_excel_dates_dimensions_and_formulas(call):
    workbook = Workbook()
    workbook.active.append(["Day", "Name"])
    workbook.active.append([datetime(2024, 1, 1), "x"])
    workbook.save(call.local / "a.xlsx")
    with zipfile.ZipFile(call.local / "a.xlsx") as package:
        parts = {name: package.read(name) for name in package.namelist()}
    parts["xl/worksheets/sheet1.xml"] = parts["xl/worksheets/sheet1.xml"].replace(b'ref="A1:B2"', b'ref="A1"')
    with zipfile.ZipFile(call.local / "b.xlsx", "w") as package:
        for name, content in parts.items():
            package.writestr(name, content)
    assert call("read_local_file", path=str(call.local / "b.xlsx"))["result"][0]["rows"] == [{"Day": "2024-01-01", "Name": "x"}]
    workbook.active["B2"] = "=1+1"
    workbook.save(call.local / "c.xlsx")
    assert "never calculated" in call.error("read_local_file", path=str(call.local / "c.xlsx"))


def test_the_row_limit_covers_all_files_of_a_reply(call):
    for name in ("a.csv", "b.tsv"):
        (call.local / name).write_text("n\n" + "1\n" * 200)
    answer = call("read_latest_local_files", folder=str(call.local), patterns=["*.csv", "*.tsv"], tail_lines=50)["result"]
    assert [len(item["rows"]) for item in answer] == [50, 0]
    assert answer[1]["moreRows"]


def test_wide_tables_and_long_lines_are_cut_visibly(call):
    (call.local / "wide.csv").write_text(",".join(f"c{n}" for n in range(100)) + "\n" + (",".join(["x" * 900] * 100) + "\n") * 5)
    wide = call("read_local_file", path=str(call.local / "wide.csv"))["result"][0]
    assert (len(wide["rows"]), wide["moreRows"], wide["nextStartLine"]) == (1, True, 2)
    (call.local / "long.log").write_text("x" * 5000)
    long = call("read_local_file", path=str(call.local / "long.log"))["result"][0]
    assert long["text"].endswith("...") and "1 lines" in long["linesCut"]


def test_own_results_and_lock_files_are_never_the_newest(call):
    for name in ("real.csv", "IntuneMCP_x.csv", "~$real.csv"):
        (call.local / name).write_text("n\n1\n")
    answer = call("read_latest_local_files", folder=str(call.local), patterns=["*.csv"])["result"]
    assert [os.path.basename(item["file"]) for item in answer] == ["real.csv"]


def test_a_broken_file_does_not_hide_the_others(call):
    with zipfile.ZipFile(call.local / "a.docx", "w") as package:
        package.writestr("other.xml", "")
    (call.local / "a.log").write_text("fine")
    answer = call("read_latest_local_files", folder=str(call.local), patterns=["*.docx", "*.log"])["result"]
    assert "cannot be read" in answer[0]["error"]
    assert answer[1]["text"] == "fine"


def test_only_result_files_are_read_from_the_output_folder(call):
    call.output.mkdir()
    for name in ("budget.csv", "IntuneMCP_a.csv"):
        (call.output / name).write_text("n\n1\n")
    steps = [{"op": "output", "tab": "T"}]
    assert call("process_local_files", inputs=[{"name": "t", "path": str(call.output / "IntuneMCP_a.csv")}], steps=steps)["total"] == 1
    assert "Only these folders" in call.error("process_local_files", inputs=[{"name": "t", "path": str(call.output / "budget.csv")}], steps=steps)


def test_personal_numbers_in_column_names_are_hidden(call):
    path = call.local / "a.csv"
    path.write_text("Ann,123-45-6789\nBo,1\n")
    assert "123-45-6789" not in str(call("read_local_file", path=str(path)))
    message = call.error("process_local_files", inputs=[{"name": "t", "path": str(path)}], steps=[{"op": "sort", "by": [{"column": "x"}]}])
    assert "123-45-6789" not in message


def test_repeated_cells_do_not_slow_down_the_formula_check(call):
    path = call.local / "a.xlsx"
    with zipfile.ZipFile(path, "w") as package:
        package.writestr("xl/worksheets/sheet1.xml", "<c " * 200_000)
    start = time.monotonic()
    call.error("read_local_file", path=str(path))
    assert time.monotonic() - start < 10


def test_csv_cells_are_quoted_for_every_separator(tmp_path):
    write_csv(tmp_path / "a.csv", [{"n": "x;=1+1"}])
    assert '"x;=1+1"' in (tmp_path / "a.csv").read_text(encoding="utf-8-sig")


@pytest.mark.parametrize("name", ["terraform.tfstate.backup", "server.key.bak", "x.tfvars", ".bash_history", "ConsoleHost_history.txt", "kubeconfig"])
def test_copies_of_credential_files_are_refused(call, name):
    (call.local / name).write_text("private")
    assert "credentials" in call.error("read_local_file", path=str(call.local / name))


def test_an_unclosed_quote_is_reported_instead_of_losing_rows(call):
    (call.local / "a.tsv").write_text('Name\tItem\nA\t"19 monitor\nB\tx\nC\ty\n')
    assert "cannot be read" in call.error("read_local_file", path=str(call.local / "a.tsv"))


def test_the_end_of_a_file_survives_the_size_limit(call):
    (call.local / "a.log").write_text("".join(f"{number} {'x' * 200}\n" for number in range(1, 2001)))
    answer = call("read_local_file", path=str(call.local / "a.log"), tail_lines=1000)["result"][0]
    lines = answer["text"].splitlines()
    assert lines[-1].startswith("2000 ") and answer["lastLine"] == 2000 and answer["moreLines"]
    assert lines[0].startswith(f"{answer['firstLine']} ")
    wide = ",".join(f"c{number}" for number in range(200))
    rows = "".join(",".join([f"row{number}", *["y" * 900] * 199]) + "\n" for number in range(5))
    (call.local / "a.csv").write_text(f"{wide}\n{rows}")
    answer = call("read_local_file", path=str(call.local / "a.csv"), tail_lines=3)["result"][0]
    assert answer["rows"][-1]["c0"] == "row4" and answer["moreRows"]


def test_shifted_rows_are_reported_on_the_first_page(call):
    (call.local / "a.csv").write_text("n,Cost\nA,1,200\n" + "B,5\n" * 100)
    assert "1 rows have more cells" in call("read_local_file", path=str(call.local / "a.csv"), max_lines=5)["result"][0]["notes"][0]


def test_a_blocked_subfolder_is_reported(call):
    (call.local / "Sessions").mkdir()
    (call.local / "Sessions" / "a.log").write_text("x")
    answer = call("read_latest_local_files", folder=str(call.local), patterns=["*.log"], subfolders=["Sess*"])["result"]
    assert "1 matching files or subfolders were skipped" in answer[0]["note"]


def test_a_damaged_document_does_not_hide_the_others(call):
    path = call.local / "a.docx"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as package:
        package.writestr("word/document.xml", "<a>" + "text " * 5000 + "</a>")
    content = bytearray(path.read_bytes())
    content[60:70] = b"\xff" * 10
    path.write_bytes(content)
    (call.local / "a.log").write_text("fine")
    answer = call("read_latest_local_files", folder=str(call.local), patterns=["*.docx", "*.log"])["result"]
    assert "cannot be read" in answer[0]["error"] and answer[1]["text"] == "fine"


def test_a_text_box_is_read_once(call):
    word = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:m="http://schemas.openxmlformats.org/markup-compatibility/2006"'
    box = "<w:p><w:r><w:t>Box</w:t></w:r></w:p>"
    body = f"<w:document {word}><w:body><w:p><w:r><w:t>Out</w:t><m:AlternateContent><m:Choice>{box}</m:Choice><m:Fallback>{box}</m:Fallback></m:AlternateContent></w:r></w:p></w:body></w:document>"
    with zipfile.ZipFile(call.local / "a.docx", "w") as package:
        package.writestr("word/document.xml", body)
    assert call("read_local_file", path=str(call.local / "a.docx"))["result"][0]["text"] == "Out\nBox"


def test_uncalculated_formulas_are_found_in_prefixed_xml(call):
    with zipfile.ZipFile(call.local / "a.xlsx", "w") as package:
        package.writestr("xl/worksheets/sheet1.xml", '<x:c r="B2"><x:f>1+1</x:f></x:c>')
    steps = [{"op": "output", "tab": "T"}]
    assert "never calculated" in call.error("process_local_files", inputs=[{"name": "t", "path": str(call.local / "a.xlsx")}], steps=steps)


@pytest.mark.parametrize("name", ["apikey.txt", "api_keys.json", ".dockercfg", ".git", "pwd.txt", "server.key.txt", "appsettings.json", "autounattend.xml", "sysprep.inf", "prod.env.local", ".gitconfig", "logins.json", "x.p12.zip"])
def test_more_credential_names_are_refused(call, name):
    (call.local / name).write_text("private")
    assert "credentials" in call.error("read_local_file", path=str(call.local / name))


def test_an_endless_sheet_is_refused(call):
    path = call.local / "a.xlsx"
    book = Workbook()
    book.active.append(["n"])
    book.save(path)
    with zipfile.ZipFile(path) as package:
        parts = {name: package.read(name) for name in package.namelist()}
    parts["xl/worksheets/sheet1.xml"] = parts["xl/worksheets/sheet1.xml"].replace(b"</sheetData>", b'<row r="1000000000000"><c r="A1000000000000"><v>1</v></c></row></sheetData>')
    with zipfile.ZipFile(path, "w") as package:
        for name, content in parts.items():
            package.writestr(name, content)
    assert "more rows than an Excel sheet" in call.error("read_local_file", path=str(path))


def test_many_equal_headers_are_named_quickly(call):
    (call.local / "a.csv").write_text(",".join(["a"] * 16_000) + "\n1\n")
    started = time.monotonic()
    assert "do not fit" in call.error("read_local_file", path=str(call.local / "a.csv"))
    assert time.monotonic() - started < 10
    (call.local / "b.csv").write_text(",".join(["a"] * 17_000) + "\n1\n")
    assert "more than 16384 columns" in call.error("read_local_file", path=str(call.local / "b.csv"))


def test_a_wide_first_row_stays_inside_the_reply_limit(call):
    (call.local / "a.csv").write_text(",".join(f"c{number}" for number in range(1000)) + "\n" + ",".join(["x" * 900] * 1000) + "\n")
    row = call("read_local_file", path=str(call.local / "a.csv"))["result"][0]["rows"][0]
    assert len(str(row)) < 110_000 and "more columns do not fit" in row["..."]
