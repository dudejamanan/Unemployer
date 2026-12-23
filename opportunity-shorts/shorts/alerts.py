"""Desktop notifications for failures that need a person, rate-limited per cause.

The worker once logged "YouTube authorization expired" every minute for 23 days
without anyone seeing it. A health file nobody reads is not an alert.
"""
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

BALLOON = (
    "Add-Type -AssemblyName System.Windows.Forms; Add-Type -AssemblyName System.Drawing; "
    "$n = New-Object System.Windows.Forms.NotifyIcon; "
    "$n.Icon = [System.Drawing.SystemIcons]::Warning; "
    "$n.BalloonTipTitle = $env:ALERT_TITLE; $n.BalloonTipText = $env:ALERT_TEXT; "
    "$n.Visible = $true; $n.ShowBalloonTip(20000); Start-Sleep -Seconds 25; $n.Dispose()"
)


def due(state_path, key, every_hours, now=None):
    """True when this cause has not been announced within `every_hours`."""
    now = now or datetime.now(timezone.utc)
    try:
        state = json.loads(Path(state_path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        state = {}
    last = state.get(key)
    if last and now - datetime.fromisoformat(last) < timedelta(hours=every_hours):
        return False
    state[key] = now.isoformat()
    Path(state_path).write_text(json.dumps(state), encoding='utf-8')
    return True


def notify(state_path, key, title, text, every_hours=6):
    """Show a Windows balloon without blocking the worker; a no-op elsewhere."""
    if not due(state_path, key, every_hours):
        return False
    if os.name != 'nt':
        return True
    env = {**os.environ, 'ALERT_TITLE': title[:63], 'ALERT_TEXT': text[:255]}
    try:
        subprocess.Popen(['powershell', '-NoProfile', '-WindowStyle', 'Hidden', '-Command', BALLOON],
                         env=env, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return False
    return True
