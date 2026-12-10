"""Schematic posting (ported from Donut Network Railway): points, who may manage, post layout, migration."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mongomock  # noqa: E402

from utils import schematic_parse as P  # noqa: E402
from utils import schematic_points as sp  # noqa: E402


class PureLogicTests(unittest.TestCase):
    def test_clamp(self):
        self.assertEqual(sp.clamp_points("12"), 12)
        self.assertEqual(sp.clamp_points("0"), 0)
        self.assertIsNone(sp.clamp_points("-1"))
        self.assertIsNone(sp.clamp_points("abc"))
        self.assertIsNone(sp.clamp_points("100001"))
        self.assertEqual(sp.clamp_points("", 7), 7)

    def test_default_and_override(self):
        self.assertEqual(sp.default_points({}), 10)
        self.assertEqual(sp.default_points({"points_default": 25}), 25)
        self.assertEqual(sp.default_points({"points_default": 0}), 0)       # 0 is a real value, not "unset"
        self.assertEqual(sp.points_for_pair({"points_default": 25}, {"points": None}), 25)
        self.assertEqual(sp.points_for_pair({"points_default": 25}, {}), 25)
        self.assertEqual(sp.points_for_pair({"points_default": 25}, {"points": 5}), 5)
        self.assertEqual(sp.points_for_pair({"points_default": 25}, {"points": 0}), 0)
        self.assertEqual(sp.points_for_pair({"points_default": 25}, {"points": ""}), 25)

    def test_role_gate_is_owner_plus_role(self):
        """This bot passes False for Administrator / Manage Server: only the owner (bypass) or the role count."""
        s = {"role_id": "55"}
        self.assertTrue(sp.may_manage(s, ["55"]))
        self.assertTrue(sp.may_manage(s, [55]))                       # ids may be ints
        self.assertFalse(sp.may_manage(s, ["56"]))
        self.assertTrue(sp.may_manage(s, [], bypass=True))            # server owner
        self.assertFalse(sp.may_manage({}, ["55"]))                   # no role set: owner only
        self.assertFalse(sp.may_manage({"role_id": "junk"}, ["junk"]))

    def test_render(self):
        self.assertIn("Nobody", sp.render_leaderboard([]))
        out = sp.render_leaderboard([("1", 30, 3), ("2", 10, 1)])
        self.assertIn("<@1>", out)
        self.assertIn("**30**", out)
        self.assertNotIn("1 schematics", out)


def _rec(db, n, uid, pts, status="posted", guild="1"):
    db["schematics"].insert_one({"guild_id": guild, "number": n, "status": status, "points": pts,
                                 "awarded_to": uid, "awarded_name": f"user{uid}"})


class DbTests(unittest.TestCase):
    def test_top_and_reset(self):
        db = mongomock.MongoClient().db
        _rec(db, 1, "a", 10)
        _rec(db, 2, "a", 10)
        _rec(db, 3, "b", 25)
        _rec(db, 4, "c", 20)
        _rec(db, 5, "", 10)                      # "Add by hand": nobody
        _rec(db, 6, "d", 0)                      # no points
        _rec(db, 7, "e", 99, status="posting")   # unfinished: ignored
        _rec(db, 8, "z", 500, guild="2")         # other server: ignored
        self.assertEqual(sp.top_points(db, "1"), [("b", 25, 1), ("a", 20, 2), ("c", 20, 1)])
        self.assertEqual(sp.reset_points(db, "1"), 6)
        self.assertEqual(sp.top_points(db, "1"), [])
        self.assertEqual(db["schematics"].count_documents({"guild_id": "1"}), 7)   # schematics are kept
        self.assertEqual(sp.top_points(db, "2"), [("z", 500, 1)])

    def test_delete_removes_points(self):
        db = mongomock.MongoClient().db
        _rec(db, 1, "a", 10)
        _rec(db, 2, "a", 10)
        db["schematics"].delete_one({"guild_id": "1", "number": 2})
        self.assertEqual(sp.top_points(db, "1"), [("a", 10, 1)])


class CogHelperTests(unittest.TestCase):
    def test_numbers_are_never_reused_and_sources_are_unique(self):
        from pymongo.errors import DuplicateKeyError
        from cogs import schematics as S
        db = mongomock.MongoClient().db
        S.ensure_indexes(db)                      # the unique (guild, number) index is what enforces this
        base = lambda src: {"guild_id": "1", "source_message_id": src, "status": "posting"}  # noqa: E731
        self.assertEqual(S.reserve_record(db, "1", base("a"), None), 1)
        self.assertEqual(S.reserve_record(db, "1", base("b"), None), 2)
        self.assertEqual(S.reserve_record(db, "1", base("c"), 133), 133)          # explicit SN
        self.assertEqual(S.reserve_record(db, "1", base("d"), None), 134)         # counter moved past it
        db["schematics"].delete_one({"guild_id": "1", "number": 134})
        self.assertEqual(S.reserve_record(db, "1", base("e"), None), 135)         # deleted numbers stay retired
        with self.assertRaises(S.NumberTaken):
            S.reserve_record(db, "1", base("f"), 2)
        with self.assertRaises(DuplicateKeyError):
            S.reserve_record(db, "1", base("a"), None)                            # same message twice

    def test_old_registry_setup_is_carried_over(self):
        from cogs import schematics as S
        db = mongomock.MongoClient().db
        db["schematic_settings"].insert_one({"_id": "9", "forward_channel_ids": ["11", "12", "30"],
                                             "post_channel_id": "30", "role_id": "55", "seq": 41})
        db["schematic_settings"].insert_one({"_id": "8", "role_id": "5"})             # nothing to carry
        self.assertEqual(S.migrate_legacy(db), 1)
        doc = db["schematic_settings"].find_one({"_id": "9"})
        self.assertEqual([(p["forward_channel_id"], p["post_channel_id"]) for p in doc["pairs"]],
                         [("11", "30"), ("12", "30")])                                # post channel is never a forward channel
        self.assertEqual(doc["role_id"], "55")
        self.assertEqual(db["schematic_counters"].find_one({"_id": "9"})["last"], 41)
        self.assertEqual(S.migrate_legacy(db), 0)                                     # runs once
        self.assertEqual(S.reserve_record(db, "9", {"guild_id": "9", "source_message_id": "x"}, None), 42)


class PostOrderTests(unittest.TestCase):
    POSTER = "123456789012345678"

    def lines(self, pair):
        return P.render_post(pair, "Farm", "Bob", 5, poster_id=self.POSTER).split("\n")

    def test_description_under_title_blank_line_creator_above_poster(self):
        pair = {"description": "DESC", "poster_format": "By: Poster Here"}
        self.assertEqual(self.lines(pair), ["Farm", "DESC", "", "Original Creator: Bob", f"By: <@{self.POSTER}>", "SN:5"])

    def test_header_above_the_title(self):
        pair = {"header": "HDR", "description": "DESC"}
        self.assertEqual(self.lines(pair)[:5], ["HDR", "Farm", "DESC", "", "Original Creator: Bob"])

    def test_header_below_the_title_description_goes_under_the_header(self):
        pair = {"header": "HDR", "header_position": "below", "description": "DESC"}
        self.assertEqual(self.lines(pair)[:5], ["Farm", "HDR", "DESC", "", "Original Creator: Bob"])

    def test_no_description_no_gap(self):
        self.assertEqual(self.lines({}), ["Farm", "Original Creator: Bob", "SN:5"])

    def test_long_description_is_cut_to_fit(self):
        out = P.render_post({"description": "x" * 5000}, "Farm", "Bob", 5)
        self.assertLessEqual(len(out), 2000)
        self.assertTrue(out.endswith("Original Creator: Bob\nSN:5"))

    def test_sn_hidden_only_when_turned_off(self):
        self.assertTrue(P.render_post({}, "Farm", "Bob", 5).endswith("SN:5"))
        self.assertTrue(P.render_post({"show_sn": True}, "Farm", "Bob", 5).endswith("SN:5"))
        self.assertEqual(P.render_post({"show_sn": False}, "Farm", "Bob", 5), "Farm\nOriginal Creator: Bob")


if __name__ == "__main__":
    unittest.main()
