"""Build Service dashboard form: values that reach the bot must be what cogs/builds.py expects."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from utils import build_settings_form as bsf  # noqa: E402


class Form(dict):
    def getlist(self, k):
        v = self.get(k, [])
        return v if isinstance(v, list) else [v]


ROLES = [{"id": "10", "name": "Builder"}, {"id": "11", "name": "Manager"}]
CHANNELS = [{"id": "20", "name": "pay-log"}, {"id": "21", "name": "reviews"}]
CATS = [{"id": "30", "name": "Build Tickets"}]


def parse(**kw):
    return bsf.parse_settings(Form(kw), CATS, ROLES, CHANNELS)


def test_amounts():
    assert bsf.parse_amount("250") == 250 and bsf.parse_amount("2.5k") == 2500
    assert bsf.parse_amount("1.5m") == 1_500_000 and bsf.parse_amount("1,000") == 1000
    assert bsf.parse_amount("") == 0 and bsf.parse_amount("0") == 0
    assert bsf.parse_amount("0", allow_zero=False) is None
    assert bsf.parse_amount("abc") is None and bsf.parse_amount("-5") is None


def test_defaults_and_matching():
    upd, unset, err = parse(category_name="build tickets", finished_category_name="Finished")
    assert err is None
    assert upd["category_id"] == "30" and upd["category_name"] == "build tickets"   # existing category matched
    assert upd["finished_category_id"] == "" and upd["finished_category_name"] == "Finished"  # bot creates it
    assert upd["fee_percent"] == 15 and upd["max_tickets_per_user"] == 2 and upd["price_per_block"] == 0


def test_only_real_roles_and_channels_are_accepted():
    upd, _, err = parse(ping_role_id="999", manager_role_id="11", payment_log_channel_id="20",
                        review_channel_id="888", allow_role_ids=["10", "777"])
    assert err is None
    assert upd["ping_role_id"] == "" and upd["manager_role_id"] == "11"
    assert upd["payment_log_channel_id"] == "20" and upd["review_channel_id"] == ""
    assert upd["allow_role_ids"] == ["10"]


def test_legacy_keys_are_removed_on_save():
    _, unset, _ = parse()
    assert "log_channel_id" in unset and "ping_role_ids" in unset and "ticket_category_id" in unset


def test_bad_values_are_rejected():
    assert parse(receiver_ign="bad name!")[2] == "receiver_ign"
    assert parse(price_per_block="lots")[2] == "ppb"
    assert parse(fee_percent="150")[2] == "fee" and parse(fee_percent="12.5")[2] == "fee"
    assert parse(max_tickets_per_user="0")[2] == "ticket_limit"
    assert parse(panel_color="blue")[2] == "color"
    assert parse(panel_color="5865F2")[0]["panel_color"] == "#5865f2"


def test_owner_cuts_come_out_of_the_server_fee():
    ok = parse(fee_percent="20", owner_ign="Boss", owner_fee_percent="5", owner2_ign="Co", owner2_fee_percent="10")[0]
    assert ok["owner_fee_percent"] == 5 and ok["owner2_fee_percent"] == 10 and ok["owner2_ign"] == "Co"
    assert parse(fee_percent="20", owner_ign="Boss", owner_fee_percent="25")[2] == "owner_fee"
    assert parse(fee_percent="20", owner_ign="Boss", owner_fee_percent="15", owner2_ign="Co", owner2_fee_percent="10")[2] == "owner2_fee"
    assert parse(owner_fee_percent="5")[2] == "owner_ign_missing"
    assert parse(fee_percent="20", owner_ign="Boss", owner_fee_percent="5", owner2_ign="boss", owner2_fee_percent="5")[2] == "owner2_same"
    assert parse(fee_percent="20", owner_ign="Boss", owner_fee_percent="5", owner2_ign="Co")[0]["owner2_ign"] == ""  # no cut -> no 2nd owner


def test_image_sniffing_uses_the_bytes_not_the_name():
    assert bsf.sniff_image(b"\x89PNG\r\n\x1a\n....")[0] == "png"
    assert bsf.sniff_image(b"\xff\xd8\xff\xe0...")[0] == "jpg"
    assert bsf.sniff_image(b"GIF89a....")[0] == "gif"
    assert bsf.sniff_image(b"RIFF\x00\x00\x00\x00WEBPVP8")[0] == "webp"
    assert bsf.sniff_image(b"<html>not an image</html>") is None


def test_money_format():
    assert bsf.fmt_price(1_500_000) == "$1.50M" and bsf.fmt_price(250_000) == "$250.00K" and bsf.fmt_price(12) == "$12"
