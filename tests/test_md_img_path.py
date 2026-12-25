"""Regression coverage for the standalone Markdown image checker and fixer."""

import runpy
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def checker():
    script = Path(__file__).resolve().parents[1] / "code" / "md_img_path.py"
    return SimpleNamespace(**runpy.run_path(str(script)))


def write_file(path, content="image"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode("utf-8"))
    return path


def test_standalone_entry_without_installed_package(tmp_path):
    script = Path(__file__).resolve().parents[1] / "code" / "md_img_path.py"
    result = subprocess.run([sys.executable, "-I", str(script), "--help"], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "--fix" in result.stdout


@pytest.mark.parametrize("include_hidden", [False, True])
def test_skip_directories_even_when_explicitly_selected(tmp_path, checker, include_hidden):
    root = tmp_path / "workspace"
    visible = write_file(root / "project" / "note.md")
    hidden = write_file(root / ".other" / "note.md")
    for name in ("_system", ".stfolder", ".stversions"):
        excluded = write_file(root / "project" / name / "nested" / "note.md")
        assert list(checker.iter_md_files(excluded, include_hidden)) == []
        assert list(checker.iter_md_files(excluded.parent, include_hidden)) == []
    expected = {visible, hidden} if include_hidden else {visible}
    assert set(checker.iter_md_files(root, include_hidden)) == expected


@pytest.mark.parametrize(
    ("location", "old_target", "new_target"),
    [
        ("project/reviewed/note.md", "../../data/paper/images/a.png", "../../../data/paper/images/a.png"),
        ("project/note.md", "../../../data/paper/images/a.png", "../../data/paper/images/a.png"),
    ],
)
def test_repair_depth_after_review_move(tmp_path, checker, monkeypatch, location, old_target, new_target):
    write_file(tmp_path / "data" / "paper" / "images" / "a.png")
    md = write_file(tmp_path / "workspace" / location, f'![Figure]({old_target} "Title")\r\n')
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    assert checker.main([str(md)]) == 1
    original = md.read_bytes()
    assert checker.main([str(md), "--fix"]) == 0
    assert md.read_bytes() == original.replace(old_target.encode(), new_target.encode())
    assert checker.repair_file(md) == []


@pytest.mark.parametrize(
    ("location", "image", "old_target", "new_target"),
    [
        ("reviewed/note.md", "images/a.png", "images/a.png", "../images/a.png"),
        ("note.md", "reviewed/images/a.png", "images/a.png", "reviewed/images/a.png"),
        ("note.md", "images/a.png", "reviewed/images/a.png", "images/a.png"),
    ],
)
def test_repair_local_assets(tmp_path, checker, location, image, old_target, new_target):
    project = tmp_path / "workspace" / "project"
    write_file(project / image)
    md = write_file(project / location, f"![Figure]({old_target})")
    assert checker.repair_file(md) == [(1, old_target, new_target)]
    assert checker.check_file(md) == ([], [], 1)


def test_preserve_html_titles_query_fragments_and_line_endings(tmp_path, checker):
    project = tmp_path / "workspace" / "project"
    write_file(project / "images" / "a b.png")
    md = write_file(
        project / "reviewed" / "note.md",
        '![图](<images/a b.png#fig> "图题")\r\n<img src="images/a%20b.png?v=1#fig" width="20">\r\n',
    )
    assert len(checker.repair_file(md)) == 2
    assert md.read_bytes().decode() == (
        '![图](<../images/a%20b.png#fig> "图题")\r\n<img src="../images/a%20b.png?v=1#fig" width="20">\r\n'
    )
    assert checker.check_file(md) == ([], [], 2)


def test_ambiguous_missing_and_existing_links(tmp_path, checker):
    project = tmp_path / "workspace" / "project"
    write_file(project / "images" / "a.png")
    write_file(project / "reviewed" / "images" / "a.png")
    md = write_file(
        project / "draft" / "note.md",
        "![ambiguous](images/a.png)\n![missing](images/missing.png)\n![valid](../images/a.png)",
    )
    original = md.read_bytes()
    assert checker.main([str(md), "--fix"]) == 1
    assert md.read_bytes() == original
    broken, external, ok = checker.check_file(md)
    assert len(broken) == 2
    assert external == []
    assert ok == 1


def test_external_and_fragment_links_remain_intact(tmp_path, checker):
    targets = ["https://example.org/a.png", "//example.org/a.png", "data:image/png;base64,AA", "#fig"]
    md = write_file(tmp_path / "workspace" / "note.md", "\n".join(f"![a]({target})" for target in targets))
    original = md.read_bytes()
    assert checker.repair_file(md) == []
    broken, external, ok = checker.check_file(md)
    assert broken == []
    assert len(external) == 4
    assert ok == 0
    assert md.read_bytes() == original


def test_fix_never_writes_excluded_files(tmp_path, checker):
    root = tmp_path / "workspace"
    write_file(tmp_path / "data" / "a.png")
    excluded = write_file(root / "_system" / "note.md", "![a](data/a.png)")
    assert checker.main([str(root), "--include-hidden", "--fix"]) == 0
    assert excluded.read_text() == "![a](data/a.png)"


def test_failed_replace_preserves_original_and_cleans_temporary_file(tmp_path, checker, monkeypatch):
    project = tmp_path / "workspace" / "project"
    write_file(project / "images" / "a.png")
    md = write_file(project / "reviewed" / "note.md", "![a](images/a.png)")
    original = md.read_bytes()

    def fail_replace(source, destination):
        raise OSError("replacement failed")

    monkeypatch.setattr(checker.os, "replace", fail_replace)
    with pytest.raises(OSError, match="replacement failed"):
        checker.repair_file(md)
    assert md.read_bytes() == original
    assert list(md.parent.iterdir()) == [md]


@pytest.mark.parametrize("answer", ["y", "YES", "n", "", "unexpected"])
def test_default_prompts_after_check_and_only_writes_on_confirmation(tmp_path, checker, monkeypatch, capsys, answer):
    project = tmp_path / "workspace" / "project"
    write_file(project / "images" / "a.png")
    md = write_file(project / "reviewed" / "note.md", "![a](images/a.png)")
    original = md.read_bytes()
    prompts = []

    def confirm(prompt):
        assert md.read_bytes() == original
        output = capsys.readouterr().out
        assert md.name in output
        assert "images/a.png" not in output
        prompts.append(prompt)
        return answer

    monkeypatch.setattr("builtins.input", confirm)
    accepted = answer.lower() in {"y", "yes"}
    assert checker.main([str(project)]) == (0 if accepted else 1)
    assert len(prompts) == 1
    expected = b"![a](../images/a.png)" if accepted else original
    assert md.read_bytes() == expected
    output = capsys.readouterr().out
    assert f"repaired refs : {int(accepted)}" in output
    assert f"broken refs   : {int(not accepted)}" in output


@pytest.mark.parametrize("exception", [EOFError, KeyboardInterrupt])
def test_input_ends_without_confirmation(tmp_path, checker, monkeypatch, exception):
    project = tmp_path / "workspace" / "project"
    write_file(project / "images" / "a.png")
    md = write_file(project / "reviewed" / "note.md", "![a](images/a.png)")
    original = md.read_bytes()

    def stop_input(prompt):
        raise exception

    monkeypatch.setattr("builtins.input", stop_input)
    assert checker.main([str(md)]) == 1
    assert md.read_bytes() == original


@pytest.mark.parametrize("mode", ["valid", "missing", "fix"])
def test_no_prompt_for_valid_unrepairable_or_explicit_fix(tmp_path, checker, monkeypatch, mode):
    project = tmp_path / "workspace" / "project"
    write_file(project / "images" / "a.png")
    target = "../images/a.png" if mode == "valid" else "images/a.png"
    if mode == "missing":
        target = "missing.png"
    md = write_file(project / "reviewed" / "note.md", f"![a]({target})")

    def unexpected_prompt(prompt):
        pytest.fail("Unexpected confirmation prompt")

    monkeypatch.setattr("builtins.input", unexpected_prompt)
    arguments = [str(md), "--fix"] if mode == "fix" else [str(md)]
    assert checker.main(arguments) == (1 if mode == "missing" else 0)


@pytest.mark.parametrize("answer", ["y\n", "n\n", ""])
def test_real_cli_confirmation(tmp_path, answer):
    script = Path(__file__).resolve().parents[1] / "code" / "md_img_path.py"
    project = tmp_path / "workspace" / "project"
    write_file(project / "images" / "a.png")
    md = write_file(project / "reviewed" / "note.md", "![a](images/a.png)")
    result = subprocess.run(
        [sys.executable, "-I", str(script), str(project)],
        input=answer,
        capture_output=True,
        text=True,
        timeout=10,
    )
    accepted = answer == "y\n"
    assert result.returncode == (0 if accepted else 1), result.stderr
    assert "[y/N]" in result.stdout
    assert md.read_text() == ("![a](../images/a.png)" if accepted else "![a](images/a.png)")


def test_clean_scan_only_prints_summary(tmp_path, checker, capsys):
    project = tmp_path / "workspace" / "project"
    write_file(project / "images" / "a.png")
    write_file(project / "valid.md", "![a](images/a.png)")
    write_file(project / "empty.md", "No images")
    write_file(project / "external.md", "![a](https://example.org/a.png)")
    assert checker.main([str(project)]) == 0
    assert capsys.readouterr().out.strip().splitlines() == [
        "--- summary ---",
        "files scanned : 3",
        "images ok     : 1",
        "repaired refs : 0",
        "broken refs   : 0",
        "external links: 1",
    ]


def test_errors_only_list_affected_markdown_files(tmp_path, checker, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    project = tmp_path / "workspace" / "project"
    write_file(project / "valid.md", "No images")
    write_file(project / "broken.md", "![a](missing-a.png)\n![b](missing-b.png)")
    assert checker.main([str(project)]) == 1
    output = capsys.readouterr().out
    before_summary = output.split("--- summary ---")[0].strip().splitlines()
    assert before_summary == ["✗ workspace/project/broken.md"]
    assert "broken refs   : 2" in output
