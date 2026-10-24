# Morning (VPS). Read-only except the first line; nothing here touches the daily test, its scores.db or its cron.
git -C /path/to/cipher-swarm-v2 fetch origin swarm-2.0 && git -C /path/to/cipher-swarm-v2 merge --ff-only origin/swarm-2.0   # first time: git -C /path/to/cipher-swarm worktree add -B swarm-2.0 ../cipher-swarm-v2 origin/swarm-2.0
cd /path/to/cipher-swarm-v2
python3 tools/morning_check.py --repo /path/to/cipher-swarm --archive archive/collector.db; echo "exit=$?"   # 0 fine, 1 warn, 2 fail
python3 tools/collector_check.py --archive archive/collector.db; echo "exit=$?"
python3 tools/collector_digest.py --archive archive/collector.db | tee -a archive/digests.txt   # keep it; a closed day's line must never change
python3 -W ignore -m unittest discover -s tests -p test_forecast_equivalence.py   # needs git history; OK in about a minute
# The collector cron line is yours to install, once (I never installed it): 25,55 * * * *  cd /path/to/cipher-swarm-v2 && ./collect.sh >> archive/collect.log 2>&1
# DECISION, not urgent (after the 14-day test ends, about 2026-11-07): Hyperliquid predicted funding is never used (nextFundingTime is the start of the current hour). Fixing it changes forecasts and restarts the test window: fix it in its own PR, or drop the feature. PR #5 itself is forecast-neutral by test.
