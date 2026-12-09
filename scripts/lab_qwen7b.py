"""Manage the user-owned Qwen server through an authenticated SSH master.

Usage: .venv/bin/python scripts/lab_qwen7b.py status|start|stop|tunnel
Authenticate once in your terminal if needed:
  ssh -M -S /tmp/skillweaver-lab-ssh -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -o ControlPersist=2h -fN 28762@121.250.212.1
"""
from __future__ import annotations

import argparse
import base64
from pathlib import Path
import subprocess
import sys


def sync_file(ssh: list[str], host: str, path: Path) -> None:
    """Upload deployment assets without stdin (Windows OpenSSH compatibility)."""
    source = base64.b64encode(path.read_bytes()).decode('ascii')
    for offset in range(0, len(source), 512):
        mode = 'WriteAllText' if offset == 0 else 'AppendAllText'
        remote = (
            "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; "
            "$root=Join-Path $env:USERPROFILE 'SkillWeaver-Qwen7B'; "
            "New-Item -ItemType Directory -Force -Path $root | Out-Null; "
            f"[IO.File]::{mode}((Join-Path $root 'script-upload.b64'),'{source[offset:offset+512]}'); "
        )
        encoded = base64.b64encode(remote.encode('utf-16-le')).decode('ascii')
        subprocess.run(ssh + [host, 'powershell', '-NoProfile', '-EncodedCommand', encoded],
                       check=True, timeout=30, stdout=subprocess.DEVNULL)
    filename = path.name.replace("'", "''")
    remote = (
        "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; "
        "$root=Join-Path $env:USERPROFILE 'SkillWeaver-Qwen7B'; "
        f"[IO.File]::WriteAllBytes((Join-Path $root '{filename}'),"
        "[Convert]::FromBase64String([IO.File]::ReadAllText((Join-Path $root 'script-upload.b64')))); "
    )
    encoded = base64.b64encode(remote.encode('utf-16-le')).decode('ascii')
    subprocess.run(ssh + [host, 'powershell', '-NoProfile', '-EncodedCommand', encoded],
                   check=True, timeout=30)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['status', 'start', 'stop', 'tunnel'])
    parser.add_argument('--control-path', default='/tmp/skillweaver-lab-ssh')
    parser.add_argument('--host', default='28762@121.250.212.1')
    parser.add_argument('--sync-script', action='store_true', help='Upload the PowerShell script before running the action')
    args = parser.parse_args()
    ssh = ['ssh', '-n', '-S', args.control_path, '-o', 'BatchMode=yes']
    if args.action == 'tunnel':
        return subprocess.call(ssh + ['-O', 'forward', '-L', '127.0.0.1:18087:127.0.0.1:18087', args.host])

    if args.sync_script:
        for path in (Path(__file__).with_suffix('.ps1'),
                     Path(__file__).with_name('qwen25_coder_tools.jinja')):
            sync_file(ssh, args.host, path)
    remote = (
        "$ProgressPreference='SilentlyContinue'; "
        "$script=Join-Path $env:USERPROFILE 'SkillWeaver-Qwen7B\\lab_qwen7b.ps1'; "
        f"& powershell -NoProfile -ExecutionPolicy Bypass -File $script -Action {args.action}; "
        "exit $LASTEXITCODE"
    )
    encoded = base64.b64encode(remote.encode('utf-16-le')).decode('ascii')
    result = subprocess.run(ssh + [args.host, 'powershell', '-NoProfile', '-EncodedCommand', encoded], capture_output=True, timeout=60)
    sys.stdout.write(result.stdout.decode('utf-8', errors='replace'))
    sys.stderr.write(result.stderr.decode('utf-8', errors='replace'))
    return result.returncode


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except subprocess.TimeoutExpired:
        print('SSH command timed out; reconnect the shared SSH master and retry.', file=sys.stderr)
        raise SystemExit(1)
    except subprocess.CalledProcessError as exc:
        print(f'SSH script synchronization failed (exit {exc.returncode}).', file=sys.stderr)
        raise SystemExit(1)
