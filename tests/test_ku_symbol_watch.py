import asyncio, json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ku_exam

def run(c): return asyncio.run(c)

def test_parse():
    assert ku_exam.parse_ku_watch_request(
        "my result code is 12730, notify me pass or fail when it publishes"
    ) == {"action": "on", "query": "12730"}
    assert ku_exam.parse_ku_watch_request(
        "watch my KU result 041103-25")["query"] == "041103-25"
    assert ku_exam.parse_ku_watch_request(
        "stop my KU result watch") == {"action": "off"}
    assert ku_exam.parse_ku_watch_request("follow Barcelona") is None

class Chan:
    id = ku_exam.TEST_CHANNEL_ID
    def __init__(self): self.sent = []
    async def send(self, content, **kw): self.sent.append(content)

class Bot:
    def __init__(self, chan): self.chan = chan
    def get_channel(self, cid): return self.chan

POST = {"id": 99, "date": "2026-12-31", "slug": "result-x",
        "link": "https://exam.ku.edu.np/?p=99",
        "title": {"rendered": "Result of B.E."}}

def test_watch_pings_once(tmp_path):
    chan = Chan(); bot = Bot(chan); state = tmp_path / "s.json"
    async def fetch(url):
        return [dict(POST, id=1, link="https://exam.ku.edu.np/?p=1")]
    async def check(url):
        return {"ok": True, "matches": []}
    r = run(ku_exam.set_symbol_watch(bot, 7, chan.id, "12730",
                                     fetch=fetch, fetch_check=check,
                                     state_path=state))
    assert r["found"] is None and r["baseline_ids"] == [1]
    # state survives normalise/save round-trip
    st = ku_exam._load_state(state)
    assert st["symbol_watches"][0]["query"] == "12730"
    watches = st["symbol_watches"]
    def persist():
        st["symbol_watches"] = watches
        ku_exam._save_state(st, state)
    async def found(url):
        assert "12730" in url
        return {"ok": True, "matches": [{
            "status": "fail", "notice": "Result of B.E.",
            "link": POST["link"], "roll": "12730",
            "courses": ["MATH 104"],
            "pdf": "https://exam.ku.edu.np/wp-content/uploads/x.pdf"}]}
    # discord stub for AllowedMentions/Object
    import types
    d = types.ModuleType("discord")
    d.AllowedMentions = lambda **kw: kw
    d.Object = lambda id: id
    sys.modules["discord"] = d
    sent = run(ku_exam._process_symbol_watches(
        bot, watches, [POST], persist, fetch_check=found))
    assert sent == 1 and len(chan.sent) == 1
    assert "<@7>" in chan.sent[0] and "Failed" in chan.sent[0]
    # again: no duplicate
    sent = run(ku_exam._process_symbol_watches(
        bot, watches, [POST], persist, fetch_check=found))
    assert sent == 0 and len(chan.sent) == 1
    # off removes
    r = run(ku_exam.set_symbol_watch(bot, 7, chan.id, None,
                                     action="off", state_path=state))
    assert r["removed"] == 1

def test_not_found_silent(tmp_path):
    chan = Chan(); bot = Bot(chan)
    watches = [{"user_id": 7, "channel_id": chan.id, "query": "12730",
                "baseline_ids": [], "notified_ids": [],
                "pending_posts": {}, "created_at": 0}]
    async def check(url): return {"ok": True, "matches": []}
    sent = run(ku_exam._process_symbol_watches(
        bot, watches, [POST], lambda: None, fetch_check=check))
    assert sent == 0 and chan.sent == []
    assert watches[0]["pending_posts"] == {}
