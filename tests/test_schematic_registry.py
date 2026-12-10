"""Schematic registry: forwarded text -> title / description / the file's ORIGINAL SN (never ours)."""
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from utils import schematic_points as sp  # noqa: E402


def parse(text, name="build.litematic"):
    return sp.parse_forward_text(text, name)


def test_original_sn_is_split_out_of_the_title():
    assert parse("SN 123 Castle") == {"title": "Castle", "description": "", "original_sn": "123"}
    assert parse("Castle SN#45")["title"] == "Castle"
    assert parse("S/N: 0034 Iron farm")["original_sn"] == "0034"
    assert parse("Serial No. 88 Base")["original_sn"] == "88"
    assert parse("#12 | Tower") == {"title": "Tower", "description": "", "original_sn": "12"}


def test_a_card_from_this_registry_keeps_its_number_as_original():
    r = parse("\U0001F5BC\ufe0f SN #7 \u00b7 Castle\nBy Alex")
    assert r["original_sn"] == "7" and r["title"] == "Castle" and r["description"] == "By Alex"
    r = parse("**#7**")        # just our header: no title text, so the file name is the title
    assert r["original_sn"] == "7" and r["title"] == "build"


def test_whole_title_and_description_are_kept():
    r = parse("sn-9 - Big Farm\nmade by Bob\nsecond line")
    assert r == {"title": "Big Farm", "description": "made by Bob\nsecond line", "original_sn": "9"}


def test_no_false_serials():
    assert parse("Snowman build")["original_sn"] == ""
    assert parse("Castle #5 front") == {"title": "Castle #5 front", "description": "", "original_sn": ""}
    assert parse("my_build_v2")["title"] == "my_build_v2"


def test_no_text_uses_the_file_name():
    assert parse("", "iron_farm.litematic")["title"] == "iron_farm"


def test_very_long_first_line_overflows_into_the_description():
    r = parse("A" * 250)
    assert len(r["title"]) == 200 and r["description"] == "A" * 50


def test_only_owner_or_the_picked_role_manage():
    assert sp.may_manage({}, [], bypass=True)
    assert sp.may_manage({"role_id": "5"}, [5])
    assert not sp.may_manage({"role_id": "5"}, [9])
    assert not sp.may_manage({}, [5])           # no role set -> owner only (no Administrator bypass)
