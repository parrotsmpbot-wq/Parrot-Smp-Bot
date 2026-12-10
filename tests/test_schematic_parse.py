import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils import schematic_parse as sp  # noqa: E402

SAMPLE = (
    ":emoji_129: Stash Pale with Regear and stasis Made By ItzFlowy\n"
    " Donut Schematics\n"
    "`Taking This Schematic and posting it in your own server without credit will result in "
    "scammer role on 10+ servers and blacklists`\n"
    " Original Creator: @itzflowy\n"
    "SN:133"
)


class ParseTests(unittest.TestCase):
    def test_real_sample(self):
        r = sp.parse_message(SAMPLE)
        self.assertEqual(r["title"], "Stash Pale with Regear and stasis")
        self.assertEqual(r["creator"], "ItzFlowy")      # same name in both places: proper capitals win
        self.assertEqual(r["sn"], 133)

    def test_original_creator_beats_made_by_when_names_differ(self):
        r = sp.parse_message("Farm Made By Bob\nOriginal Creator: Alice")
        self.assertEqual(r["creator"], "Alice")

    def test_custom_emoji_token_stripped(self):
        r = sp.parse_message("<a:gem:123456789012345678> Big Farm Made By Bob\nSN:7")
        self.assertEqual(r["title"], "Big Farm")
        self.assertEqual(r["creator"], "Bob")
        self.assertEqual(r["sn"], 7)

    def test_labels(self):
        r = sp.parse_message("Title: Wither Cage\nCreator: @Alex\n")
        self.assertEqual((r["title"], r["creator"], r["sn"]), ("Wither Cage", "Alex", None))

    def test_made_by_label_line(self):
        r = sp.parse_message("Iron Farm\nMade by: Sam")
        self.assertEqual((r["title"], r["creator"]), ("Iron Farm", "Sam"))

    def test_no_labels_leaves_creator_missing(self):
        r = sp.parse_message("Cool Base")
        self.assertEqual(r["title"], "Cool Base")
        self.assertIsNone(r["creator"])

    def test_title_with_by_word_is_kept(self):
        r = sp.parse_message("Stand by me base\nCreator: Zed")
        self.assertEqual(r["title"], "Stand by me base")
        self.assertEqual(r["creator"], "Zed")

    def test_empty(self):
        self.assertEqual(sp.parse_message(""), {"title": None, "creator": None, "sn": None})

    def test_boilerplate_only(self):
        r = sp.parse_message("Donut Schematics\n`without credit scammer`")
        self.assertIsNone(r["title"])

    def test_sn_variants(self):
        self.assertEqual(sp.parse_message("A\nSN: 55")["sn"], 55)
        self.assertEqual(sp.parse_message("A\nS/N #56")["sn"], 56)


class AiReplyTests(unittest.TestCase):
    def test_fenced_json(self):
        r = sp.parse_ai_reply('```json\n{"title": "Tower", "creator": "@Max", "sn": 4}\n```')
        self.assertEqual((r["title"], r["creator"], r["sn"]), ("Tower", "Max", 4))

    def test_garbage(self):
        self.assertEqual(sp.parse_ai_reply("sorry"), {"title": None, "creator": None, "sn": None})

    def test_nulls(self):
        r = sp.parse_ai_reply('{"title": null, "creator": "", "sn": null}')
        self.assertEqual(r, {"title": None, "creator": None, "sn": None})


class ExtractAiFirstTests(unittest.TestCase):
    ODD = "check this out!! 🔥\nthe wither cage v2\nbuilt & designed by ~ Zed ~\nsn 12"

    def _ai(self, reply):
        return mock.patch.object(sp, "ai_extract", return_value=reply)

    def test_ai_answer_is_used(self):
        with self._ai({"title": "the wither cage v2", "creator": "Zed", "sn": 12}):
            r = sp.extract(self.ODD)
        self.assertEqual((r["title"], r["creator"], r["sn"]), ("the wither cage v2", "Zed", 12))

    def test_invented_names_are_rejected(self):
        with self._ai({"title": "Totally Made Up", "creator": "Nobody", "sn": 999}):
            r = sp.extract(SAMPLE)
        self.assertEqual((r["title"], r["creator"], r["sn"]), ("Stash Pale with Regear and stasis", "ItzFlowy", 133))

    def test_ai_fills_what_rules_cannot(self):
        with self._ai({"title": "Cool Base", "creator": "Max", "sn": None}):
            r = sp.extract("Cool Base\nfrom the legend Max")
        self.assertEqual((r["title"], r["creator"]), ("Cool Base", "Max"))

    def test_ai_off_or_failed_falls_back_to_rules(self):
        with self._ai({"title": None, "creator": None, "sn": None}):
            r = sp.extract(SAMPLE)
        self.assertEqual((r["title"], r["creator"], r["sn"]), ("Stash Pale with Regear and stasis", "ItzFlowy", 133))
        self.assertEqual(sp.extract(SAMPLE, use_ai=False)["creator"], "ItzFlowy")

    def test_explicit_sn_in_text_wins_over_ai(self):
        with self._ai({"title": "Stash Pale with Regear and stasis", "creator": "ItzFlowy", "sn": 5}):
            self.assertEqual(sp.extract(SAMPLE)["sn"], 133)


class FormatTests(unittest.TestCase):
    def test_filename(self):
        self.assertEqual(
            sp.build_filename("Title Here - Creator Here", "Stash Pale", "ItzFlowy", 133, ".litematic"),
            "Stash Pale - ItzFlowy.litematic")

    def test_filename_illegal_chars_and_sn(self):
        self.assertEqual(
            sp.build_filename("SN Here_Title Here", 'A/B:C*?"x', "me", 9, ".schem"), "9_ABCx.schem")

    def test_filename_default_and_empty(self):
        self.assertEqual(sp.build_filename("", "T", "C", None, ".nbt"), "T - C.nbt")
        self.assertEqual(sp.build_filename("Title Here", "???", "C", None, ".nbt"), "schematic.nbt")

    def test_filename_length_capped(self):
        n = sp.build_filename("Title Here", "x" * 500, "c", None, ".nbt")
        self.assertLessEqual(len(n), 104)

    def test_apply_template(self):
        self.assertEqual(sp.apply_template(":G: Title Here :G:", sp.TITLE_PH, "Farm", "x"), ":G: Farm :G:")
        self.assertEqual(sp.apply_template("title here", sp.TITLE_PH, "Farm", "x"), "Farm")
        self.assertEqual(sp.apply_template("", sp.CREATOR_PH, "Bob", sp.DEFAULT_CREATOR_FORMAT),
                         "Original Creator: Bob")
        self.assertEqual(sp.apply_template("Fixed text", sp.TITLE_PH, "Farm", "x"), "Fixed text")


class EmojiTests(unittest.TestCase):
    EM = [("ANIMTED_BLUEGEM", 111111111111111111, True), ("Plain", 222222222222222222, False)]

    def test_exact_and_animated(self):
        self.assertEqual(sp.convert_emojis(":ANIMTED_BLUEGEM: Hi", self.EM),
                         "<a:ANIMTED_BLUEGEM:111111111111111111> Hi")

    def test_case_insensitive_fallback(self):
        self.assertEqual(sp.convert_emojis(":plain:", self.EM), "<:Plain:222222222222222222>")

    def test_unknown_left_alone(self):
        self.assertEqual(sp.convert_emojis(":nope: and 12:30:45", self.EM), ":nope: and 12:30:45")

    def test_already_converted_untouched(self):
        s = "<:Plain:222222222222222222>"
        self.assertEqual(sp.convert_emojis(s, self.EM), s)


class RenderTests(unittest.TestCase):
    PAIR = {"header": "NEW SCHEM", "title_format": ":ANIMTED_BLUEGEM: Title Here :ANIMTED_BLUEGEM:",
            "creator_format": "Original Creator: Creator Here", "description": "Credit required."}

    def test_full(self):
        out = sp.render_post(self.PAIR, "Stash Pale", "ItzFlowy", 133,
                             emojis=[("ANIMTED_BLUEGEM", 111111111111111111, True)])
        self.assertEqual(out, "NEW SCHEM\n<a:ANIMTED_BLUEGEM:111111111111111111> Stash Pale "
                              "<a:ANIMTED_BLUEGEM:111111111111111111>\n"
                              "Credit required.\n\nOriginal Creator: ItzFlowy\nSN:133")   # blank line between description and creator

    def test_no_header_no_desc(self):
        out = sp.render_post({"title_format": "Title Here"}, "T", "C", None)
        self.assertEqual(out, "T\nOriginal Creator: C")

    def test_length_cap(self):
        out = sp.render_post({"description": "x" * 5000}, "T", "C", 5)
        self.assertLessEqual(len(out), 2000)
        self.assertTrue(out.endswith("SN:5"))


if __name__ == "__main__":
    unittest.main()
