# SPDX-License-Identifier: AGPL-3.0-or-later
import unittest
from copy import deepcopy

from mapping import propose_channels


def channel(cid, name="general", parent=None, kind=0, **details):
    return {"id": str(cid), "type": kind, "name": name, "parent_id": parent,
            "permission_overwrites": [], **details}


def deny_read(guild):
    return [{"id": guild, "type": 0, "allow": "0", "deny": "1024"}]


class ChannelProposalTests(unittest.TestCase):
    def test_exact_category_and_root(self):
        src = [channel(1, "会議", kind=4), channel(2, parent="1"), channel(3)]
        dst = [channel(9), channel(8, parent="7"), channel(7, "会議", kind=4)]
        before = deepcopy((src, dst))
        report = propose_channels(src, dst)
        self.assertEqual(before, (src, dst))
        self.assertEqual(report, propose_channels(src, dst))
        self.assertEqual(report["suggestions"], [
            {"discord": "2", "fluxer": "8", "type": 0, "path": "会議 / general", "warnings": []},
            {"discord": "3", "fluxer": "9", "type": 0, "path": "general", "warnings": []},
        ])
        self.assertFalse(report["unmatched_fluxer"])

    def test_no_fallback_by_name_case_or_type(self):
        src = [channel(1, "A", kind=4), channel(2, parent="1"), channel(3, "General")]
        dst = [channel(7, "B", kind=4), channel(8, parent="7"), channel(9)]
        dst.extend(channel(10 + k, "General", kind=k) for k in (2, 5, 10, 11, 12, 15, 16))
        report = propose_channels(src, dst)
        self.assertFalse(report["suggestions"])
        self.assertEqual(len(report["skipped"]), 7)
        self.assertEqual(len(report["missing"]), 2)
        self.assertEqual(len(report["unmatched_fluxer"]), 2)

    def test_duplicate_names_on_either_side(self):
        for src, dst in (([channel(1), channel(2)], [channel(9)]),
                         ([channel(1)], [channel(8), channel(9)])):
            report = propose_channels(src, dst)
            self.assertFalse(report["suggestions"])
            self.assertEqual(len(report["ambiguous"]), len(src))
            self.assertEqual(len(report["unmatched_fluxer"]), len(dst))

    def test_duplicate_category_name(self):
        src = [channel(1, "A", kind=4), channel(2, parent="1"), channel(3, "A", kind=4)]
        dst = [channel(7, "A", kind=4), channel(8, parent="7")]
        report = propose_channels(src, dst)
        self.assertFalse(report["suggestions"])
        self.assertEqual(report["ambiguous"][0]["candidates"], ["8"])

    def test_unknown_parent_duplicate_id_fail_closed(self):
        report = propose_channels([channel(1, parent="9"), channel(2), channel(2, "B")],
                                  [channel(5), channel(6, "B")])
        self.assertEqual(len(report["skipped"]), 3)
        self.assertFalse(report["suggestions"])
        with self.assertRaises(ValueError):
            propose_channels([{"id": "bogus"}], [])

    def test_permissions_checked_at_both_levels(self):
        src = [channel(1, "A", kind=4, permission_overwrites=deny_read("100")),
               channel(2, parent="1", guild_id="100", nsfw=True,
                       permission_overwrites=deny_read("100"))]
        dst = [channel(7, "A", kind=4), channel(8, parent="7", guild_id="200")]
        flags = propose_channels(src, dst)["suggestions"][0]["warnings"]
        self.assertIn("channel_permissions_differ", flags)
        self.assertIn("category_permissions_differ", flags)
        self.assertIn("discord_category_private_access_review", flags)
        self.assertIn("channel_age_restriction_review", flags)
        dst[1]["permission_overwrites"] = deny_read("200")
        flags = propose_channels(src, dst)["suggestions"][0]["warnings"]
        self.assertNotIn("channel_permissions_differ", flags)
        self.assertIn("fluxer_channel_private_access_review", flags)

    def test_unknown_permissions_and_nonpublic_principals(self):
        src = channel(1, permission_overwrites=deny_read("888"))
        dst = channel(9, permission_overwrites=deny_read("888"))
        flags = propose_channels([src], [dst])["suggestions"][0]["warnings"]
        self.assertIn("discord_channel_custom_overwrites", flags)
        self.assertIn("channel_permissions_differ", flags)
        self.assertNotIn("888", repr(flags))
        dst.pop("permission_overwrites")
        src["permission_overwrites"][0]["allow"] = "unknown"
        flags = propose_channels([src], [dst])["suggestions"][0]["warnings"]
        self.assertIn("fluxer_channel_permissions_unknown", flags)
        self.assertIn("discord_channel_permissions_invalid", flags)


if __name__ == "__main__":
    unittest.main()
