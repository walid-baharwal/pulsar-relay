from contextlib import closing
from unittest import TestCase
from unittest.mock import patch

from message_watcher.config import ConfigError
from message_watcher.sources import build_source


class MentionTests(TestCase):
    @patch("message_watcher.providers.gchat.McpStdioClient")
    def test_missing_subject_rejects_filters_and_mismatched_identity(self, client):
        for subject, extra in [
            (None, {}),
            (None, {"mentions_only": True, "ignore_own": False}),
            ("8", {"self_user": "users/7"}),
        ]:
            call = client.return_value.call_tool
            call.reset_mock()
            call.return_value = {"subject": subject}
            with closing(
                build_source(dict(provider="gchat", mcp_command=["test"], **extra))
            ) as src:
                with self.assertRaises(ConfigError):
                    src.read_page("spaces/a", None)
                call.assert_called_once_with("authenticated_account", {})

    @patch("message_watcher.providers.gchat.McpStdioClient")
    def test_missing_subject_uses_verified_self_user(self, client):
        call = client.return_value.call_tool
        call.side_effect = [
            {"spaces": [dict(name="spaces/a", spaceType="DIRECT_MESSAGE")]},
            {"subject": None},
            {
                "messages": [
                    dict(name="spaces/a/messages/1", sender={"name": "users/7"}),
                    dict(name="spaces/a/messages/2", sender={"name": "users/8"}),
                ]
            },
        ]
        with closing(
            build_source(
                dict(
                    provider="gchat",
                    mcp_command=["test"],
                    include_dms=True,
                    self_user="users/7",
                    mentions_only=True,
                )
            )
        ) as src:
            src.list_conversations()
            self.assertEqual(
                [m.ignored for m in src.read_page("spaces/a", None).messages],
                [True, False],
            )
            self.assertEqual(call.call_count, 3)

    @patch("message_watcher.providers.gchat.McpStdioClient")
    def test_google_personal_annotations_and_dm(self, client):
        def row(uid):
            return dict(
                name="spaces/a/messages/" + uid,
                text="@Sam",
                annotations=[
                    dict(
                        type="USER_MENTION",
                        userMention={"user": {"name": "users/" + uid}},
                    )
                ],
            )

        client.return_value.call_tool.side_effect = [
            {
                "spaces": [
                    dict(name="spaces/a", spaceType="GROUP_CHAT"),
                    dict(name="spaces/b", spaceType="DIRECT_MESSAGE"),
                ]
            },
            {"subject": "7"},
            {"messages": [row("7"), row("77"), row("all")]},
            {"messages": [dict(name="spaces/b/messages/dm")]},
        ]
        cfg = dict(
            provider="gchat",
            mcp_command=["test"],
            mentions_only=True,
            include_space_ids=["spaces/a", "spaces/b"],
        )
        with closing(build_source(cfg)) as src:
            src.list_conversations()
            self.assertEqual(
                [m.ignored for m in src.read_page("spaces/a", None).messages],
                [False, True, True],
            )
            self.assertFalse(src.read_page("spaces/b", None).messages[0].ignored)
            self.assertEqual(client.return_value.call_tool.call_count, 4)

    @patch("message_watcher.providers.clickup.McpStdioClient")
    def test_clickup_group_and_thread_filter_without_extra_calls(self, client):
        def row(value, uid="6"):
            return dict(id="p", date=1, user_id=uid, content=value)

        rows = [
            row("@Sam"),
            row("[@Sam](#user_mention#7)"),
            row("[@Sam](#user_mention#77)"),
            row("[@Sam](#user_mention#7)", "7"),
        ]
        tool = client.return_value.call_tool
        tool.side_effect = [
            dict(
                channels=[
                    dict(id="g", type="GROUP_DM"),
                    dict(id="d", type="DM"),
                    dict(id="skip", type="DM"),
                ],
                has_more=False,
            ),
            dict(id=7),
            dict(messages=rows, has_more=False),
            dict(messages=[row("hello")], has_more=False),
            dict(replies=rows, has_more=False),
        ]
        cfg = dict(
            provider="clickup",
            mcp_command=["test"],
            workspace="42",
            mentions_only=True,
            channels=["g", "d"],
            threads=["g/p"],
        )
        with closing(build_source(cfg, digest=True)) as src:
            self.assertEqual(
                [c.id for c in src.list_conversations()], ["g", "d", "g/p"]
            )
            for key in ["g", "d", "g/p"]:
                page = src.read_page(key, None)
                self.assertEqual(
                    [m.ignored for m in page.messages],
                    [False] if key == "d" else [True, False, True, True],
                )
            self.assertEqual(tool.call_count, 5)
