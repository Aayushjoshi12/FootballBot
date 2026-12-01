#!/bin/bash
# Deploy the Barça-only filter fix on the aayushbot VM.
# Run as root on the VM (Azure portal Run Command, or the user's VM terminal).
# The 4 patched files must already be in /home/aayush7525/footballbot/ before
# this runs — either copy them with the GitHub push (see README.md) and
# `git pull`, or paste them in. This script verifies, cleans bad watches,
# restarts the bot and smoke-tests the matcher.
set -u
cd /home/aayush7525/footballbot/ || exit 1
TS=$(date +%Y%m%d-%H%M%S)
echo "== backup =="
mkdir -p "backup-barca-filter-$TS"
cp normalizer.py watch.py barcelona_reminder.py tests/test_watch.py "backup-barca-filter-$TS/"
echo "== syntax check =="
python3 -m py_compile normalizer.py watch.py barcelona_reminder.py tests/test_watch.py || exit 1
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
sqlite3 football_bot.db "SELECT channel_id, game_id, home, away, league FROM watches WHERE game_id='775408758' OR home LIKE '%cyber%' OR away LIKE '%cyber%' OR league LIKE '%cyber%' OR home LIKE '%esport%' OR away LIKE '%esport%' OR league LIKE '%esport%' OR home LIKE '%(W)%' OR away LIKE '%(W)%' OR home LIKE '%Women%' OR away LIKE '%Women%' OR home LIKE '%women%' OR away LIKE '%women%';" || echo "(sqlite3 query failed — check manually)"
echo "== delete bad watch rows (cyber / esports / women's Barcelona) =="
sqlite3 football_bot.db "DELETE FROM watches WHERE game_id='775408758' OR home LIKE '%cyber%' OR away LIKE '%cyber%' OR league LIKE '%cyber%' OR home LIKE '%esport%' OR away LIKE '%esport%' OR league LIKE '%esport%' OR home LIKE '%efootball%' OR away LIKE '%efootball%' OR home LIKE '%(W)%' OR away LIKE '%(W)%' OR home LIKE '%Women%' OR away LIKE '%Women%' OR home LIKE '%women%' OR away LIKE '%women%'; SELECT changes();"
echo "== restart bot =="
systemctl restart footballbot.service
sleep 5
systemctl is-active footballbot.service
systemctl status footballbot.service --no-pager | head -15
echo "== recent bot log (last 30 lines, look for errors) =="
journalctl -u footballbot.service --no-pager -n 30 | tail -30
echo "== done. Reminder timing untouched (12h before kickoff). =="
