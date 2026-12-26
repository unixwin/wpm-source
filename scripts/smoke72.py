"""Run with 64-bit Python on a disposable Windows x64 runner after wpm install git and wpm install gawk."""
import argparse
import os
from pathlib import Path
import subprocess as sp
import tempfile


def run(args, cwd, env, limit=60):
    p = sp.run(args, cwd=cwd, env=env, capture_output=True, timeout=limit)
    print(args, p.returncode, p.stdout[:500], p.stderr[:500], flush=True)
    p.check_returncode()
    return p.stdout, p.stderr


def git_test(git, cwd, env):
    run([git, '--version'], cwd, env)
    _, err = run([git, 'init', 'sample'], cwd, env)
    if b'templates not found' in err.lower() or not (cwd/'sample/.git/info/exclude').is_file():
        raise RuntimeError('Git templates unavailable')
    run([git, 'clone', '--depth', '1', 'https://github.com/unixwin/wpm-source.git', 'copy'], cwd, env, 180)
    run([git, '-C', 'copy', 'rev-parse', '--verify', 'HEAD'], cwd, env)


def dll_test(root, cwd, env):
    # Keep stdin open while the real executable waits for its first record.
    entry = root/'usr/bin/gawk.exe'
    payload = root/'opt/gawk/gawk.exe'
    expected = payload.with_name('libgmp-10.dll')
    for path in (entry, payload, expected):
        if not path.is_file():
            raise FileNotFoundError(path)
    ps = Path(env['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'
    script = r"""
$ErrorActionPreference = 'Stop'
for ($i=0; $i -lt 20; $i++) {
    $child = Get-CimInstance Win32_Process -Filter "ParentProcessId=$env:SHIM_PID AND Name='gawk.exe'"
    foreach ($c in $child) {
        $p = Get-Process -Id $c.ProcessId
        if ($p.Path -ne $env:PAYLOAD_EXE) { continue }
        foreach ($m in $p.Modules) {
            if ($m.ModuleName -eq 'libgmp-10.dll') {
                Write-Output $m.FileName
                if ($m.FileName -eq $env:EXPECTED_DLL) { exit 0 }
                exit 2
            }
        }
    }
    Start-Sleep -Milliseconds 250
}
exit 3
"""
    with sp.Popen([entry, '-M', '{print $1 + $2}'], cwd=cwd, env=env,
                  stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.PIPE) as p:
        try:
            run([ps, '-NoProfile', '-NonInteractive', '-Command', script], cwd,
                dict(env, SHIM_PID=str(p.pid), PAYLOAD_EXE=str(payload), EXPECTED_DLL=str(expected)), 30)
        finally:
            try:
                out, err = p.communicate(b'20 22\n', timeout=10)
            except sp.TimeoutExpired:
                p.kill()
                p.communicate()
                raise
            print(entry, p.returncode, out, err)
        if p.returncode or out.strip() != b'42':
            raise RuntimeError('gawk arithmetic failed')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('root', type=Path)
    args = parser.parse_args()
    if os.name != 'nt':
        parser.error('requires Windows x64')
    root = args.root.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix='wpm 72 ') as folder:
        cwd = Path(folder)
        system = os.environ['SystemRoot']
        env = dict(SystemRoot=system, WINDIR=system, TEMP=folder, TMP=folder, HOME=folder,
                   USERPROFILE=folder, PATH=os.pathsep.join([str(root/'usr/bin'), system+r'\System32', system]),
                   GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='NUL', GIT_TERMINAL_PROMPT='0',
                   GIT_ALLOW_PROTOCOL='https', LC_ALL='C')
        dll_test(root, cwd, env)
        git_test(root/'usr/bin/git.exe', cwd, env)


if __name__ == '__main__':
    main()
