"""Choose-a-result /ku-check tests — mocked minter list + scoped
responses, no network, no Discord posting. Symbol queries in
fixtures only; nothing here logs or stores a real query."""
import asyncio
import copy
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    import discord  # noqa: F401
except ModuleNotFoundError:  # sandbox without discord.py: same
    # minimal stub the other KU test files install (never a
    # cruder one — test files share one process under pytest).
    discord = types.ModuleType("discord")

    class _File:
        def __init__(self, fp, filename=None):
            self.fp, self.filename = fp, filename

    class _Object:
        def __init__(self, id):
            self.id = id

    class _AllowedMentions:
        def __init__(self, everyone=True, roles=True, users=True):
            self.everyone, self.roles, self.users = \
                everyone, roles, users

    discord.File = _File
    discord.Object = _Object
    discord.AllowedMentions = _AllowedMentions
    sys.modules["discord"] = discord

import ku_exam  # noqa: E402

LIST_DATA = {"ok": True, "notices": [
    {"id": 11841, "date": "2026-12-28T11:00:00",
     "title": "Result of B.E. First Year First Semester",
     "link": "https://exam.ku.edu.np/?p=11841",
     "pdfs": ["https://exam.ku.edu.np/wp-content/uploads/R.pdf"]},
    {"id": 11800, "date": "2026-12-20T09:00:00",
     "title": "Result of B.Sc. Computer Science " + "x" * 120,
     "link": "https://exam.ku.edu.np/?p=11800", "pdfs": []},
    {"id": "bad", "title": "broken row"},
]}

FAIL_MATCH = {"notice": "Result of B.E. First Year First Semester",
              "date": "2026-12-28T11:00:00",
              "link": "https://exam.ku.edu.np/?p=11841",
              "pdf": "https://exam.ku.edu.np/wp-content/uploads/R.pdf",
              "page": 9, "status": "fail", "roll": "12650",
              "reg": "041103-25",
              "courses": ["PHYS 102"], "conflict": False}
OTHER_MATCH = dict(FAIL_MATCH, notice="Result of B.Sc. Computer Science",
                   date="2026-12-20T09:00:00",
                   link="https://exam.ku.edu.np/?p=11800",
                   status="pass", courses=[])


def notices():
    return ku_exam._normalise_ku_notices(copy.deepcopy(LIST_DATA))


def test_notice_list_fetch_cache_and_failure():
    ku_exam._ku_notice_cache.update(at=0.0, notices=[])
    seen = []

    async def fetch(url):
        seen.append(url)
        return copy.deepcopy(LIST_DATA)

    got = asyncio.run(ku_exam.fetch_ku_notices(fetch=fetch, now=1000))
    assert [n["id"] for n in got] == [11841, 11800]  # bad row dropped
    assert got[0]["date"] == "2026-12-28"
    assert seen == ["https://minter.balenshah.tech/api/ku-result"
                    "?list=1&posts=20"]

    async def boom(url):
        raise OSError("down")

    # Inside 5-min cache: no refetch. After: stale cache, no crash.
    assert asyncio.run(ku_exam.fetch_ku_notices(
        fetch=boom, now=1100))[0]["id"] == 11841
    assert asyncio.run(ku_exam.fetch_ku_notices(
        fetch=boom, now=2000))[0]["id"] == 11841


def test_autocomplete_choices():
    choices = ku_exam.ku_notice_choices(notices())
    assert choices[0] == ("2026-12-28 — Result of B.E. First Year "
                          "First Semester", "11841")
    assert len(choices[1][0]) == 100  # Discord name cap
    assert ku_exam.ku_notice_choices(notices(), "b.e.") == [choices[0]]
    assert ku_exam.ku_notice_choices(notices(), "11800") == [choices[1]]
    assert ku_exam.ku_notice_choices(notices(), "zzz") == []
    many = [{"id": i, "title": f"Result {i}", "date": "2026-01-01"}
            for i in range(40)]
    assert len(ku_exam.ku_notice_choices(many)) == 25


def test_validate_post_id():
    assert ku_exam.validate_ku_post_id(None) is None
    assert ku_exam.validate_ku_post_id("") is None
    assert ku_exam.validate_ku_post_id("11841") == 11841
    for bad in ("abc", "-1", "0", "1.5", "@everyone"):
        try:
            ku_exam.validate_ku_post_id(bad)
            raise AssertionError(f"accepted {bad!r}")
        except ValueError:
            pass
    assert ku_exam.find_ku_notice(notices(), "11841")["id"] == 11841
    assert ku_exam.find_ku_notice(notices(), 999) is None


def test_scoped_fetch_sends_post_param():
    seen = []

    async def fetch(url):
        seen.append(url)
        return {"ok": True, "matches": []}

    asyncio.run(ku_exam.fetch_ku_check("12650", fetch=fetch,
                                       post_id=11841))
    assert seen == ["https://minter.balenshah.tech/api/ku-result"
                    "?q=12650&post=11841&posts=30"]
    # Backwards compatible: plain symbol check unchanged.
    asyncio.run(ku_exam.fetch_ku_check("12650", fetch=fetch))
    assert seen[-1].endswith("?q=12650")


def test_scoped_format_fail_subjects_and_filtering():
    notice = notices()[0]
    # API ignored post= and returned another notice's match too:
    # only the chosen notice's FAIL + failed subjects may show.
    data = {"ok": True, "type": "roll", "scannedNotices": 20,
            "matches": [copy.deepcopy(OTHER_MATCH),
                        copy.deepcopy(FAIL_MATCH)]}
    text = ku_exam.format_ku_check(data, notice=notice)
    assert "Chosen result:" in text and "2026-12-28" in text
    assert "Failed" in text and "Failed subjects: PHYS 102" in text
    assert "Passed" not in text and "B.Sc" not in text
    assert "PDF page: 9" in text and "R.pdf" in text


def test_scoped_format_pass_and_notice_id_match():
    notice = notices()[0]
    match = dict(copy.deepcopy(FAIL_MATCH), status="pass",
                 courses=[], noticeId=11841)
    del match["link"]  # id alone must scope it
    text = ku_exam.format_ku_check(
        {"ok": True, "type": "roll", "matches": [match]},
        notice=notice)
    assert "Passed" in text


def test_scoped_not_found_is_not_failed():
    notice = notices()[0]
    # Found only in a different notice -> not found in chosen one.
    data = {"ok": True, "type": "roll", "scannedNotices": 20,
            "matches": [copy.deepcopy(OTHER_MATCH)]}
    text = ku_exam.format_ku_check(data, notice=notice)
    assert "Not found in this chosen result" in text
    assert "does **not** mean failed" in text
    assert "R.pdf" in text and "?p=11841" in text
    assert "Failed subjects" not in text
    # Plain (unscoped) not-found wording unchanged.
    plain = ku_exam.format_ku_check(
        {"ok": True, "type": "roll", "scannedNotices": 8,
         "matches": []})
    assert "latest KU result notices" in plain


def test_bot_wiring_choose_flow():
    src = (Path(__file__).resolve().parents[1] / "bot.py").read_text()
    assert src.count('name="ku-check"') == 1
    assert "@app_commands.autocomplete(result=ku_result_autocomplete)" in src
    assert "ku_exam.fetch_ku_notices()" in src
    assert "post_id=post_id" in src
    assert "format_ku_check(data, notice=notice)" in src
    assert "ephemeral=True" in src
