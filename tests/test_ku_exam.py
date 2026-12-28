"""KU exam watcher tests — mocked fetch + mocked Discord, no network."""
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ku_exam  # noqa: E402

OLD = {"id": 11836, "date": "2026-12-23T18:46:23",
       "slug": "result-of-undergraduate", "link": "https://exam.ku.edu.np/?p=11836",
       "title": {"rendered": "Result of Undergraduate &amp; BIT"}}
NOTICE = {"id": 11840, "date": "2026-12-28T10:00:00",
          "slug": "exam-schedule", "link": "https://exam.ku.edu.np/?p=11840",
          "title": {"rendered": "Examination Schedule Notice"}}
NEW = {"id": 11841, "date": "2026-12-28T11:00:00",
       "slug": "result-of-b-e", "link": "https://exam.ku.edu.np/?p=11841",
       "title": {"rendered": "Result of B.E. End Semester"}}
FULL = {**NEW, "content": {"rendered":
        '<a href="https://exam.ku.edu.np/wp-content/uploads/2026/12/Result.pdf">x</a>'
        '<a href="/wp-content/uploads/2026/12/Result.pdf">dup</a>'}}


class FakeChannel:
    def __init__(self):
        self.sent = []

    async def send(self, text):
        self.sent.append(text)


class FakeBot:
    def __init__(self):
        self.channel = FakeChannel()
        self.asked = []

    def get_channel(self, cid):
        self.asked.append(cid)
        return self.channel


def fetch_for(posts):
    async def fetch(url):
        if "posts/11841" in url:
            return FULL
        if "posts/" in url:
            return {**OLD, "content": {"rendered": ""}}
        return posts
    return fetch


def test_baseline_then_new_result_once(tmp_path):
    state = tmp_path / "state.json"
    bot = FakeBot()
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD, NOTICE]), state))
    assert out == {"baselined": 1, "posted": 0}
    assert bot.channel.sent == []  # old results never spammed

    out = asyncio.run(ku_exam.poll_once(
        bot, fetch_for([NEW, NOTICE, OLD]), state))
    assert out["posted"] == 1
    assert bot.asked == [ku_exam.TEST_CHANNEL_ID]  # test channel only
    msg = bot.channel.sent[0]
    assert "Result of B.E." in msg and "2026-12-28" in msg
    assert "https://exam.ku.edu.np/?p=11841" in msg
    assert msg.count("Result.pdf") == 1  # deduped PDF link

    out = asyncio.run(ku_exam.poll_once(
        bot, fetch_for([NEW, NOTICE, OLD]), state))  # restart-safe dedupe
    assert out["posted"] == 0
    assert len(bot.channel.sent) == 1


def test_non_test_channel_refused(tmp_path, monkeypatch):
    state = tmp_path / "state.json"
    bot = FakeBot()
    asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))
    monkeypatch.setenv("KU_EXAM_CHANNEL_ID", "123456789")
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([NEW, OLD]), state))
    assert out.get("refused_channel") is True
    assert bot.channel.sent == []


def test_filter_and_format():
    assert ku_exam.POLL_SECONDS == 120  # automatic check every 2 minutes
    assert ku_exam.is_result(OLD)
    assert not ku_exam.is_result(NOTICE)
    assert ku_exam.clean_title(OLD) == "Result of Undergraduate & BIT"
    assert ku_exam.pdf_links(FULL) == [
        "https://exam.ku.edu.np/wp-content/uploads/2026/12/Result.pdf"]
    assert os.environ.get("KU_EXAM_CHANNEL_ID") is None or True


def test_manual_posts_latest_labelled(tmp_path):
    state = tmp_path / "state.json"
    bot = FakeBot()
    asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))  # baseline
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state,
                                        manual=True))
    assert out == {"baselined": 0, "posted": 1, "latest": True}
    assert "Latest KU exam result" in bot.channel.sent[0]
    # automatic right after still posts nothing (no duplicate spam)
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))
    assert out["posted"] == 0 and len(bot.channel.sent) == 1
    # manual with a genuinely new result posts it as New, once
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([NEW, OLD]), state,
                                        manual=True))
    assert out["posted"] == 1 and "New KU exam result" in bot.channel.sent[1]
