"""Tests for the pure helpers added with the status roles, partner counter, rendering,
build service work. No Discord, no database, no network."""
import struct

import pytest


# ---------------------------------------------------------------------------
# command groups (help menus + the Commands page use the same source of truth)
# ---------------------------------------------------------------------------

def test_builder_and_build_manager_groups():
    from config.command_groups import GROUP_ORDER, group_for, BUILDER_COMMANDS, BUILD_MANAGER_COMMANDS
    assert GROUP_ORDER == ("members", "staff", "builder", "build_manager", "admin")
    assert group_for("builder claim") == "builder"
    assert group_for("bhelp") == "builder"
    assert group_for("bm panel") == "build_manager"
    assert group_for("bmhelp") == "build_manager"
    assert group_for("render") == "members"
    assert group_for("anything else") == "admin"
    assert "builder claim" in BUILDER_COMMANDS["Building"]
    assert "bm force pay" in BUILD_MANAGER_COMMANDS["Force things"]


def test_every_listed_command_has_exactly_one_group():
    from config.command_groups import MEMBER_COMMANDS, STAFF_COMMANDS, BUILDER_COMMANDS, BUILD_MANAGER_COMMANDS
    seen = set()
    for groups in (MEMBER_COMMANDS, STAFF_COMMANDS, BUILDER_COMMANDS, BUILD_MANAGER_COMMANDS):
        for names in groups.values():
            for name in names:
                assert name not in seen, f"{name} is listed twice"
                seen.add(name)


# ---------------------------------------------------------------------------
# partner counter
# ---------------------------------------------------------------------------

def test_count_invites_counts_each_link():
    from utils.partner_counter import count_invites
    assert count_invites(None) == 0
    assert count_invites("join discord.gg/abc") == 1
    assert count_invites("discord.gg/a and discord.com/invite/b") == 2
    assert count_invites("https://discordapp.com/invite/xyz") == 1
    assert count_invites("no links here") == 0


def test_links_to_count_cap_and_halving():
    from utils.partner_counter import links_to_count
    assert links_to_count(3, None, False) == 3
    assert links_to_count(3, 5, False) == 3
    assert links_to_count(9, 5, False) == 5
    assert links_to_count(9, 5, True) == 5      # ceil(9/2)
    assert links_to_count(15, 5, True) == 8     # ceil(15/2)


def test_partner_rows_sorting_and_rendering():
    from utils.partner_counter import sort_rows, render_list
    rows = sort_rows([("2", 1), ("1", 3), ("3", 3)])
    assert rows[0] == ("1", 3)
    assert rows[1] == ("3", 3)
    assert rows[2] == ("2", 1)
    text = render_list(rows)
    assert "<@1>" in text and "3 partners" in text


# ---------------------------------------------------------------------------
# status roles
# ---------------------------------------------------------------------------

def test_status_modes_and_matching():
    from utils import status_role as sr
    assert sr.normalize_mode("TAG") == "tag"
    assert sr.normalize_mode("nonsense") == "status"
    assert sr.needs_text("status") and sr.needs_text("either") and not sr.needs_text("tag")
    assert sr.status_matches("Playing with Pixel", "pixel")
    assert not sr.status_matches("Playing", "pixel")
    assert sr.status_matches("anything", "") is False  # empty needle never matches


def test_status_decide_leaves_offline_members_alone():
    from utils import status_role as sr
    assert sr.decide("status", status_known=True, status_has=True, tag_has=False) is True
    assert sr.decide("status", status_known=True, status_has=False, tag_has=False) is False
    assert sr.decide("status", status_known=False, status_has=False, tag_has=False) is None
    assert sr.decide("tag", status_known=False, status_has=False, tag_has=True) is True
    assert sr.decide("either", status_known=False, status_has=False, tag_has=False) is None
    assert sr.decide("either", status_known=True, status_has=False, tag_has=True) is True


def test_status_tag_matching_and_legacy_migration():
    from types import SimpleNamespace as NS
    from utils import status_role as sr
    pg = NS(id=5, tag="PXL", identity_enabled=True)
    assert sr.tag_matches(pg, "", 5) and not sr.tag_matches(pg, "", 6)      # empty = this server's tag
    assert sr.tag_matches(pg, "pxl", 6) and not sr.tag_matches(pg, "ABC", 5)  # tag text
    assert sr.tag_matches(pg, "5", 6) and not sr.tag_matches(pg, "7", 5)      # server id
    assert not sr.tag_matches(NS(id=5, tag="PXL", identity_enabled=None), "", 5)
    assert not sr.tag_matches(None, "", 5)
    old = {"_id": "1", "role_id": "9", "text": "px", "mode": "tag", "enabled": False}
    new = sr.legacy_to_entries(old)
    assert new[0]["id"] == "default" and new[0]["role_id"] == "9" and new[0]["enabled"] is False
    assert sr.legacy_to_entries({"_id": "1", "entries": []}) is None
    assert sr.entry_loadable({"role_id": "9", "mode": "tag"})
    assert not sr.entry_loadable({"role_id": "9", "mode": "status", "text": ""})
    assert not sr.entry_loadable({"role_id": "9", "mode": "tag", "enabled": False})


def test_status_durations_and_descriptions():
    from utils import status_role as sr
    assert sr.format_duration(0) == "<1m"
    assert sr.format_duration(60) == "1m"
    assert sr.format_duration(3725) == "1h 2m"
    assert "Nobody" in sr.active_description([])
    assert "Nobody" in sr.removed_description([])


# ---------------------------------------------------------------------------
# payment amount matching (the worker reports a display step with each amount)
# ---------------------------------------------------------------------------

def test_amount_matching_uses_display_steps():
    from utils.pay_watch import amount_matches
    assert amount_matches(1_500_000, 1_500_000, 1)
    assert amount_matches(1_560_000, 1_500_000, 1e6)     # server truncated the display
    assert amount_matches(1_450_000, 1_500_000, 1e6)     # server rounded the display up
    assert not amount_matches(1_400_000, 1_500_000, 1e6)  # a whole step below is NOT a match
    assert not amount_matches(1_500_000, 2_500_000, 1e6)


def test_parse_amount_and_ign():
    from utils.pay_watch import parse_amount, fmt_ign_ok, fmt_money
    assert parse_amount("10k") == 10_000
    assert parse_amount("1.5m") == 1_500_000
    assert parse_amount("$1,000") == 1_000
    assert parse_amount("abc") is None
    assert fmt_ign_ok("Notch") and fmt_ign_ok(".Player_1")
    assert not fmt_ign_ok("bad name!")
    assert fmt_money(1_500_000) == "$1.50M"


# ---------------------------------------------------------------------------
# build-file helpers
# ---------------------------------------------------------------------------

def test_is_schematic_name_and_bad_files():
    from utils.litematic import is_schematic_name, parse_any, LitematicError
    assert is_schematic_name("house.litematic")
    assert is_schematic_name("HOUSE.SCHEM")
    assert not is_schematic_name("readme.txt")
    with pytest.raises(LitematicError):
        parse_any(b"not a build file", "x.litematic")


def _nbt_string(s: str) -> bytes:
    b = s.encode()
    return struct.pack(">H", len(b)) + b


def test_vanilla_structure_nbt_parses():
    """A tiny vanilla structure (.nbt) with two stone blocks and one air."""
    from utils.litematic import parse_any

    def tag(t, name, payload):
        return struct.pack(">b", t) + _nbt_string(name) + payload

    def int_tag(name, value):
        return tag(3, name, struct.pack(">i", value))

    def int_array(name, values):
        return tag(11, name, struct.pack(">i", len(values)) + b"".join(struct.pack(">i", v) for v in values))

    def compound(name, children):
        return tag(10, name, b"".join(children) + b"\x00")

    def compound_body(children):
        """A compound INSIDE a list has no type byte and no name, just its children."""
        return b"".join(children) + b"\x00"

    def list_tag(name, elem_type, elements):
        return tag(9, name, struct.pack(">b", elem_type) + struct.pack(">i", len(elements)) + b"".join(elements))

    palette_entry = lambda name: compound_body([
        tag(8, "Name", _nbt_string(name)),
    ])
    block = lambda x, y, z, state: compound_body([
        list_tag("pos", 3, [struct.pack(">i", v) for v in (x, y, z)]),
        int_tag("state", state),
    ])

    children = [
        list_tag("size", 3, [struct.pack(">i", v) for v in (2, 1, 1)]),
        list_tag("palette", 10, [palette_entry("minecraft:stone"), palette_entry("minecraft:air")]),
        list_tag("blocks", 10, [block(0, 0, 0, 0), block(1, 0, 0, 0)]),
        int_tag("DataVersion", 3465),
    ]
    data = b"\x0a" + _nbt_string("") + b"".join(children) + b"\x00"
    schem = parse_any(data, "tiny.nbt")
    assert schem.size == (2, 1, 1)
    assert schem.total_blocks == 2
    assert schem.materials.get("stone") == 2


def test_block_classify_and_candidates():
    from utils import block_textures as bt
    assert bt.classify("minecraft:stone", {})[0] == "full"
    assert bt.classify("minecraft:oak_slab", {"type": "bottom"})[0] == "slab"
    assert bt.classify("minecraft:oak_slab", {"type": "double"})[0] == "full"
    assert bt.classify("minecraft:torch", {})[0] == "skip"
    top, side = bt.candidates("minecraft:grass_block")
    assert "grass_block_top" in top
    # A colour is always available, even for a block nobody has heard of.
    assert len(bt.fallback_color("minecraft:not_a_real_block")) == 3


# ── build service: payout override + live panel kind ─────────────────────
def test_build_payout_override_is_exact_and_fee_free():
    from utils import build_core as bc
    t = {"price": 120_000_000, "amount_due": 120_000_000, "payout_override": None}
    assert bc.payout_amount(t, 10) == 108_000_000          # normal: price minus the fee
    t["payout_override"] = 80_000_000
    assert bc.payout_amount(t, 10) == 80_000_000          # no fee on a set payout
    t["payout_override"] = 0
    assert bc.payout_amount(t, 10) == 0


def test_build_active_panel_kind():
    from utils import build_core as bc
    assert bc.active_panel_kind({"status": "open", "payment_status": "pending"}) == "pay"
    assert bc.active_panel_kind({"status": "open", "payment_status": "watching"}) == "pay"
    assert bc.active_panel_kind({"status": "claimed", "payment_status": "paid"}) is None
    assert bc.active_panel_kind({"status": "delivered", "payment_status": "paid",
                                 "confirmed_at": 1}) == "payout"
    assert bc.active_panel_kind({"status": "delivered", "payment_status": "paid",
                                 "confirmed_at": 1, "builder_paid": True}) is None
    assert bc.active_panel_kind({"status": "closed", "payment_status": "pending"}) is None
