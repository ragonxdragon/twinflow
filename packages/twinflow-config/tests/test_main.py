"""The process entry point: what each command prints, and what its exit code means.

The exit codes are the contract a script reads. 0 is a file that loads, 1 is a
file that does not, and 2 is a request that could not be carried out. A doctor
report full of findings is still 0, because a value left at its default is a
decision and not a failure, and a script that stopped on it would stop every
author on their first run.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from twinflow.config.__main__ import EXIT_DOES_NOT_LOAD, EXIT_OK, EXIT_REFUSED, main

FIXTURES = Path(__file__).parent / "fixtures"


def test_init_then_validate_then_doctor_is_a_clean_walk(tmp_path, capsys):
    target = tmp_path / "facility.yaml"

    assert main(["facility", "init", "--out", str(target)]) == EXIT_OK
    assert "from the micro template" in capsys.readouterr().out

    assert main(["validate", str(target), "--strict"]) == EXIT_OK
    assert "loads, with 0 warning(s)" in capsys.readouterr().out

    assert main(["facility", "doctor", str(target)]) == EXIT_OK
    out = capsys.readouterr().out
    assert "Still the micro template's value: 7" in out
    assert "Not carried by facility schema v1" in out


def test_init_refuses_a_file_that_is_already_there(tmp_path, capsys):
    target = tmp_path / "facility.yaml"
    target.write_text("mine\n", encoding="utf-8")

    assert main(["facility", "init", "--out", str(target)]) == EXIT_REFUSED
    assert "left as it is" in capsys.readouterr().err
    assert target.read_text(encoding="utf-8") == "mine\n"


def test_validate_prints_every_diagnostic_of_a_file_that_does_not_load(capsys):
    assert main(["validate", str(FIXTURES / "invalid_dangling_station.yaml")]) == EXIT_DOES_NOT_LOAD
    captured = capsys.readouterr()
    assert "TF-C101" in captured.err
    assert "loads" not in captured.out


def test_validate_prints_a_warning_and_still_loads(tmp_path, capsys):
    target = tmp_path / "facility.yaml"
    main(["facility", "init", "--out", str(target)])
    target.write_text(
        target.read_text(encoding="utf-8").replace("capacity: 1", "capacity: 0"), encoding="utf-8"
    )
    capsys.readouterr()

    assert main(["validate", str(target)]) == EXIT_OK
    out = capsys.readouterr().out
    assert "warning[TF-C301]" in out
    assert "loads, with 1 warning(s)" in out

    assert main(["validate", str(target), "--strict"]) == EXIT_DOES_NOT_LOAD


def test_the_doctor_does_not_read_a_file_that_does_not_load(capsys):
    fixture = FIXTURES / "invalid_dangling_station.yaml"
    assert main(["facility", "doctor", str(fixture)]) == EXIT_DOES_NOT_LOAD
    assert "TF-C101" in capsys.readouterr().err


@pytest.mark.parametrize("command", [["validate"], ["facility", "doctor"]])
def test_a_file_that_is_not_there_is_named(tmp_path, capsys, command):
    missing = tmp_path / "nowhere.yaml"
    assert main([*command, str(missing)]) == EXIT_REFUSED
    assert "nowhere.yaml" in capsys.readouterr().err


def test_an_unknown_template_is_refused_by_the_parser(tmp_path):
    with pytest.raises(SystemExit) as stopped:
        main(["facility", "init", "--template", "mega", "--out", str(tmp_path / "f.yaml")])
    assert stopped.value.code == EXIT_REFUSED
