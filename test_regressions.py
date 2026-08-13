#!/usr/bin/env python3
"""Regression checks for joined communities and rounds=1 comments."""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from account_store import AccountStore
from farm_worker import FarmWorker
from safe_farmer import SafeFarmer


class FailingSubscriptionsAPI:
    def _request(self, *_args, **_kwargs):
        raise RuntimeError("Reddit API request failed (HTTP 404)")


class CommentAPI:
    def __init__(self) -> None:
        self.commented: list[tuple[str, str]] = []
        self.subscribed: list[str] = []

    def get_new(self, subreddit: str, limit: int = 15):
        if subreddit == "empty":
            return []
        return [{"data": {"id": "post1", "title": "A usable post", "subreddit": subreddit}}]

    def get_hot(self, subreddit: str, limit: int = 15):
        return []

    def comment(self, parent: str, text: str):
        self.commented.append((parent, text))
        return "comment1"

    def subscribe(self, subreddit: str):
        self.subscribed.append(subreddit)


class EmptyHotAPI:
    def me(self):
        return {"is_suspended": False}

    def get_hot(self, limit: int = 3):
        return []


class AlwaysAllowedRhythm:
    def can_operate(self, _operation: str) -> bool:
        return True

    def next_delay(self, _operation: str) -> float:
        return 0


class RegressionTests(unittest.TestCase):
    def test_profile_404_keeps_three_joined_subs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = AccountStore(Path(tmp) / "accounts.json")
            store._write(
                {
                    "accounts": [
                        {
                            "username": "tester",
                            "token": "token",
                            "joined_subs": ["cats", "dogs", "handmade"],
                        }
                    ]
                }
            )
            profile = FarmWorker(store)._profile(
                {"name": "tester", "link_karma": 1, "comment_karma": 2},
                FailingSubscriptionsAPI(),
            )
            store.update("tester", profile)
            joined_subs = store.get("tester")["joined_subs"]
            print(f"joined_subs={joined_subs}")
            self.assertCountEqual(joined_subs, ["cats", "dogs", "handmade"])

    def test_rounds_one_skips_empty_sub_and_comments_once(self) -> None:
        api = CommentAPI()
        farmer = object.__new__(SafeFarmer)
        farmer.api = api
        farmer.username = "tester"
        farmer.limits = {"comment_max": 1}
        farmer.shadowban_suspected = False
        farmer.joined_subs = set()
        farmer.rhythm = AlwaysAllowedRhythm()
        farmer.comment_generator = None
        farmer.deepseek_enabled = False
        farmer.logs = []
        farmer.total_comments_today = 0
        farmer.visible_comments_today = 0

        with (
            patch("safe_farmer.reddit_auto._get_karma_based_subs", return_value=["empty", "usable"]),
            patch("safe_farmer.reddit_auto._carousel_get_post_ids", side_effect=lambda posts, count: posts[:count]),
            patch("safe_farmer.reddit_auto._generate_natural_comment", return_value="Natural comment"),
            patch("safe_farmer.VisibilityVerifier.verify_comment", return_value={"visible": True, "level": 1, "detail": "ok"}),
            patch("account_store.AccountStore.update", return_value={}),
            patch.object(SafeFarmer, "_log", autospec=True),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            farmer._comment_phase(rounds=1)

        self.assertEqual(len(api.commented), 1)
        self.assertEqual(api.subscribed, ["usable"])
        self.assertIn("usable", farmer.joined_subs)

    def test_empty_hot_listing_does_not_skip_comment_phase(self) -> None:
        farmer = object.__new__(SafeFarmer)
        farmer.api = EmptyHotAPI()
        farmer.username = "tester"
        farmer.total_karma = 0
        farmer.age_days = 30
        farmer.grace_period_enabled = True
        farmer.limits = {"comment_max": 1, "vote": True, "follow_max": 1}
        farmer.shadowban_suspected = False
        farmer.logs = []
        farmer.health_result = {"score": 100}

        with (
            patch.object(SafeFarmer, "_browse_phase"),
            patch.object(SafeFarmer, "_vote_phase"),
            patch.object(SafeFarmer, "_comment_phase") as comment_phase,
            patch.object(SafeFarmer, "_follow_phase"),
            patch.object(SafeFarmer, "_verify_phase", return_value={"score": 100}),
            patch.object(SafeFarmer, "_summary"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = farmer.run(rounds=1)

        comment_phase.assert_called_once_with(1)
        self.assertFalse(result["shadowban_suspected"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
