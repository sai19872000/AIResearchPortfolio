#!/usr/bin/env bash
# install_research_scout.sh — a systemd --user timer that runs the proactive
# research scout once a day. The scout discovers + vets new AI/ML research and
# big-lab announcements and writes the top 2-3 to Firestore `researchCandidates`;
# @Bloggersaibot then asks Sai to approve each. Probe-only: never posts.
set -euo pipefail

REPO="/home/sai/AIResearchPortfolio"
# The scout's own venv when it exists (the live unit runs from it), else system python.
PY="$REPO/.venv-scout/bin/python"
[ -x "$PY" ] || PY="/home/linuxbrew/.linuxbrew/bin/python3"
UNIT_DIR="$HOME/.config/systemd/user"
# Daily slot, local time. ONE knob: the timer fires at it and the scout stamps it on each
# pick, so the bot's card can say which morning's run a draft came from. 06:00 since
# 2026-12-11 (was 08:00): the X/Twitter source adds processing before Sai's morning.
RUN_AT="${SCOUT_RUN_AT:-06:00}"
[[ "$RUN_AT" =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]] || { echo "SCOUT_RUN_AT must be HH:MM (got '$RUN_AT')" >&2; exit 2; }
WHEN="*-*-* ${RUN_AT}:00"
mkdir -p "$UNIT_DIR"

cat > "$UNIT_DIR/saiteja-research-scout.service" <<EOF
[Unit]
Description=saiteja.ai research scout — daily discover+vet of new research/announcements (writes recommendations, never posts)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory=$REPO
Environment=PATH=/home/sai/.local/bin:/home/linuxbrew/.linuxbrew/bin:/usr/local/bin:/usr/bin:/bin
Environment=SITE_BASE_URL=https://saiteja.ai
Environment=SCOUT_RUN_AT=$RUN_AT
# Jev shadow scoring (time-boxed). Optional '-': delete the file to disable.
EnvironmentFile=-%h/.auracle/jev-blog.env
# the deep multi-agent gate makes several claude -p calls; give it room
TimeoutStartSec=1800
ExecStart=$PY $REPO/scripts/research_scout.py --once
EOF

cat > "$UNIT_DIR/saiteja-research-scout.timer" <<EOF
[Unit]
Description=Run the saiteja.ai research scout daily

[Timer]
OnCalendar=$WHEN
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now saiteja-research-scout.timer
echo "OK: saiteja-research-scout.timer enabled ($WHEN local)."
echo "Run now: systemctl --user start saiteja-research-scout.service"
echo "Logs:    journalctl --user -u saiteja-research-scout.service -f"
