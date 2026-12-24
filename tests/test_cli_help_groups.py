"""The command line takes an option by its whole name only."""

from js import command_line


def test_an_option_is_not_taken_by_a_prefix_of_its_name():
    assert command_line.parser().allow_abbrev is False
