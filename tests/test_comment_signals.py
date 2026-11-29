from ytstudio.commands.comments import Comment
from ytstudio.comment_signals import (
    duplicate_map,
    impersonation_suspect,
    is_youtube_host,
    link_hosts,
    normalize,
)


def _c(cid, text, video="v1", channel="UC_a", ts="2026-01-01T00:00:00Z"):
    return Comment(cid, "x", text, 0, ts, video_id=video, author_channel_id=channel)


class TestLinks:
    def test_hosts(self):
        assert link_hosts("go to https://Scam.example.com/a and www.foo.io") == [
            "scam.example.com",
            "foo.io",
        ]

    def test_bare_host_with_path(self):
        assert link_hosts("chat on wa.me/31612345678 or t.me/bob") == ["wa.me", "t.me"]

    def test_plain_text_has_no_links(self):
        assert link_hosts("v2.0 is great, see file.py") == []

    def test_youtube_hosts(self):
        assert is_youtube_host("youtube.com")
        assert is_youtube_host("m.youtube.com")
        assert is_youtube_host("youtu.be")
        assert not is_youtube_host("notyoutube.com")


class TestDuplicates:
    def test_normalize_ignores_case_punctuation_and_spacing(self):
        assert normalize("Free  GIFT!!! Click now") == normalize("free gift click now")

    def test_same_text_across_videos(self):
        dups = duplicate_map(
            [
                _c("b", "free gift card click my profile", "v2", "UC_b", "2026-01-02T00:00:00Z"),
                _c("a", "Free gift card, click my profile!", "v1", "UC_a"),
            ]
        )
        assert dups == {"b": "a"}

    def test_same_author_same_video(self):
        dups = duplicate_map(
            [_c("a", "subscribe to my channel please"), _c("b", "subscribe to my channel please")]
        )
        assert dups == {"b": "a"}

    def test_earlier_copy_from_same_author_after_other_author(self):
        # Order [B v1, A v1, A v1]: the second A copy points to the first A copy, not to B.
        dups = duplicate_map(
            [
                _c("b1", "join my telegram for signals", "v1", "UC_b", "2026-01-01T00:00:00Z"),
                _c("a1", "join my telegram for signals", "v1", "UC_a", "2026-01-02T00:00:00Z"),
                _c("a2", "join my telegram for signals", "v1", "UC_a", "2026-01-03T00:00:00Z"),
            ]
        )
        assert dups == {"a2": "a1"}

    def test_different_authors_same_video_not_flagged(self):
        dups = duplicate_map(
            [
                _c("a", "this helped me a lot, thanks", channel="UC_a"),
                _c("b", "this helped me a lot, thanks", channel="UC_b"),
            ]
        )
        assert dups == {}

    def test_short_text_not_flagged(self):
        assert duplicate_map([_c("a", "nice video", "v1"), _c("b", "nice video", "v2")]) == {}


class TestImpersonation:
    names = ("Test Channel", "@testchannel")

    def test_exact_copy_from_other_channel(self):
        assert impersonation_suspect("Test Channel", "UC_fake", "UC_owner", self.names)

    def test_handle_form(self):
        assert impersonation_suspect("@TestChannel", "UC_fake", "UC_owner", self.names)

    def test_near_miss(self):
        assert impersonation_suspect("Test Channe1", "UC_fake", "UC_owner", self.names)

    def test_owner_is_never_suspect(self):
        assert not impersonation_suspect("Test Channel", "UC_owner", "UC_owner", self.names)

    def test_unrelated_name(self):
        assert not impersonation_suspect("@janedoe", "UC_fake", "UC_owner", self.names)
