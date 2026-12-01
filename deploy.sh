#!/bin/bash
# Deploy the MERGED FootballBot update on the aayushbot VM:
# Barça cyber-filter fix (a6b95e57) + VM local work 29 Nov 2026
# (streamlink.py, _FEED_DOWN, MISSING_END_AFTER_S 900s, /watching label).
# Run as root on the VM (Azure portal Run Command, or the user's VM terminal).
# The merged files must already be in /home/aayush7525/footballbot/ — pull
# them with `git pull` first. This script verifies, cleans bad watches,
# restarts the bot and smoke-tests the matcher.
set -u
cd /home/aayush7525/footballbot/ || exit 1
TS=$(date +%Y%m%d-%H%M%S)
echo "== backup =="
mkdir -p "backup-merged-$TS"
cp normalizer.py watch.py barcelona_reminder.py bot.py db.py history.py providers.py streamlink.py tests/test_watch.py "backup-merged-$TS/"
echo "== syntax check =="
python3 -m py_compile normalizer.py watch.py barcelona_reminder.py bot.py db.py history.py providers.py streamlink.py tests/test_watch.py || exit 1
echo "== merge invariants (expected: football==3, simulated==2, barca-sim==1, 900==1) =="
echo -n 'sport==football in watch.py (2 Barca filters + 1 momentum check): '
grep -c '== "football"' watch.py
echo -n "is_simulated_game(g) in watch.py: "
grep -c 'not is_simulated_game(g)' watch.py
echo -n "simulated rejection in _is_barcelona: "
grep -c 'if is_simulated_game(match):' barcelona_reminder.py
echo -n "MISSING_END_AFTER_S is 900: "
grep -c 'MISSING_END_AFTER_S = 900' watch.py
echo -n "streamlink module present: "
ls streamlink.py
echo "== matcher smoke test (must print ALL SMOKE OK) =="
python3 - <<'EOF'
from normalizer import team_name_matches, search_hit_blocked_by_reserve_rule, is_simulated_game
assert team_name_matches("barcelona", "Barcelona (cyber)") is False
assert team_name_matches("barcelona", "Barcelona (W)") is False
assert team_name_matches("barcelona", "Barcelona Women") is False
assert team_name_matches("barcelona", "FC Barcelona") is True
assert team_name_matches("Barcelona II", "Barcelona II") is True
assert team_name_matches("barcelona", "Barcelona II") is False
assert search_hit_blocked_by_reserve_rule("Barcelona", "Baskonia (cyber)", "Barcelona (cyber)") is True
assert is_simulated_game({"home": "Baskonia (cyber)", "away": "Barcelona (cyber)", "league": "Cyber Football. La Liga"}) is True
assert is_simulated_game({"home": "FC Barcelona", "away": "Atlético Madrid", "league": "Spain. LaLiga"}) is False
print("ALL SMOKE OK")
EOF
[ $? -ne 0 ] && exit 1
echo "== bad watches currently stored (before cleanup) =="
# sqlite3 CLI is not installed on the VM — use python3's sqlite3
# module instead (2026-12-01: the CLI calls failed with
# "command not found" on the first deploy; the table was empty
# then, but the cleanup must work when bad rows do exist).
python3 - <<'EOF'
import sqlite3
con = sqlite3.connect("football_bot.db")
cur = con.cursor()
cond = ("game_id='775408758' OR home LIKE '%cyber%' OR away LIKE '%cyber%'"
        " OR league LIKE '%cyber%' OR home LIKE '%esport%' OR away LIKE '%esport%'"
        " OR league LIKE '%esport%' OR home LIKE '%(W)%' OR away LIKE '%(W)%'"
        " OR home LIKE '%Women%' OR away LIKE '%Women%'"
        " OR home LIKE '%women%' OR away LIKE '%women%'")
print(cur.execute(
    "SELECT channel_id, game_id, home, away, league FROM watches WHERE " + cond
).fetchall())
EOF
echo "== delete bad watch rows (cyber / esports / women's Barcelona) =="
python3 - <<'EOF'
import sqlite3
con = sqlite3.connect("football_bot.db")
cur = con.cursor()
cond = ("game_id='775408758' OR home LIKE '%cyber%' OR away LIKE '%cyber%'"
        " OR league LIKE '%cyber%' OR home LIKE '%esport%' OR away LIKE '%esport%'"
        " OR league LIKE '%esport%' OR home LIKE '%efootball%' OR away LIKE '%efootball%'"
        " OR home LIKE '%(W)%' OR away LIKE '%(W)%'"
        " OR home LIKE '%Women%' OR away LIKE '%Women%'"
        " OR home LIKE '%women%' OR away LIKE '%women%'")
cur.execute("DELETE FROM watches WHERE " + cond)
print("deleted:", cur.rowcount)
con.commit()
EOF
echo "== restart bot =="
systemctl restart footballbot.service
sleep 5
systemctl is-active footballbot.service
systemctl status footballbot.service --no-pager | head -15
echo "== recent bot log (last 30 lines, look for errors) =="
journalctl -u footballbot.service --no-pager -n 30 | tail -30
echo "== done. Reminder timing untouched (12h before kickoff). =="
