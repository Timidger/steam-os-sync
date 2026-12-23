#!/usr/bin/env python3
"""Command-line front end for the SteamOS Devkit Client.

Deploys a binary (or a folder containing it) to a SteamOS devkit, registers it
as a Steam shortcut and optionally starts it. It reuses the installed devkit
client's library, key (~/.config/steamos-devkit/devkit_rsa) and pairing, so it
behaves like the GUI's "Title Upload" + "Start" buttons.
"""

import argparse
import glob
import json
import logging
import os
import re
import shlex
import sys
import time

DEVKIT_CLIENT_DIR = os.environ.get(
    'STEAMOS_DEVKIT_CLIENT_DIR',
    os.path.expanduser('~/.local/share/Steam/steamapps/common/SteamOSDevkitClient'),
)
ENTRY_POINT = 'steamos_devkit_cli:main'

log = logging.getLogger('steamos-devkit-cli')


# --------------------------------------------------------------------------
# Bootstrap: run inside the devkit client's bundled (shiv) Python environment
# --------------------------------------------------------------------------

def _reexec_inside_devkit_pyz():
    minor = sys.version_info.minor
    pyz = os.path.join(DEVKIT_CLIENT_DIR, 'linux-client', f'devkit-gui-cp3{minor}.pyz')
    if not os.path.exists(pyz):
        available = sorted(glob.glob(os.path.join(DEVKIT_CLIENT_DIR, 'linux-client', '*.pyz')))
        sys.exit(f'error: no devkit client bundle for Python 3.{minor} ({pyz} missing).\n'
                 f'available: {", ".join(os.path.basename(p) for p in available) or "none"}\n'
                 'Set STEAMOS_DEVKIT_CLIENT_DIR if the client is installed elsewhere.')
    env = dict(os.environ)
    env['SHIV_ENTRY_POINT'] = ENTRY_POINT
    env['SHIV_PREPEND_PYTHONPATH'] = os.path.dirname(os.path.realpath(__file__))
    env['_STEAMOS_DEVKIT_CLI_ARGV'] = json.dumps(sys.argv[1:])
    os.execvpe(sys.executable, [sys.executable, pyz], env)


# --------------------------------------------------------------------------
# Helpers (only used once devkit_client is importable)
# --------------------------------------------------------------------------

RUNTIMES = {
    # cli name: RuntimeOptions member name
    'native': 'Unspecified',
    'proton': 'SteamPlay',
    'proton-experimental': 'Proton_Experimental',
    'slr1': 'SLR1',
    'slr3': 'SLR3',
    'slr4': 'SLR4',
    'slr4-arm64': 'SLR4_arm64',
}


class Args:
    """Plain attribute bag mimicking the argparse-ish objects devkit_client expects."""
    def __init__(self, **kw):
        self.__dict__.update(kw)


def patch_known_hosts():
    """The client's rsync runs ssh with StrictHostKeyChecking=no but the user's known_hosts,
    which prints a scary banner whenever the devkit's host key changed (e.g. after a reimage).
    Use /dev/null like the client's own remote shell command does."""
    import devkit_client
    orig = devkit_client.locate_cygwin_tools

    def locate():
        cygpath, ssh, rsync, known_hosts = orig()
        return cygpath, ssh, rsync, known_hosts or os.devnull
    devkit_client.locate_cygwin_tools = locate


def start_zeroconf():
    import zeroconf
    import devkit_client
    zc = zeroconf.Zeroconf()
    listener = devkit_client.ServiceListener(zc)
    zeroconf.ServiceBrowser(zc, devkit_client.STEAM_DEVKIT_TYPE, listener)
    return zc, listener


def discover(listener, seconds, settle=1.0):
    """Listen for devkits; stop `settle` seconds after the first one shows up."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if listener.devkits:
            deadline = min(deadline, time.monotonic() + settle)
        time.sleep(0.1)
    return {name: listener.address_for_service(name) for name in list(listener.devkits)}


def pick_devkit(opts, listener):
    if opts.devkit:
        return opts.devkit
    found = discover(listener, opts.discover_timeout)
    if len(found) == 1:
        name = next(iter(found))
        log.info('Using devkit %s (%s)', name, found[name])
        return name
    if not found:
        sys.exit('error: no devkit found on the network via mDNS. Pass --devkit <name-or-ip> '
                 '(or set STEAMOS_DEVKIT).')
    lines = '\n'.join(f'  {n}  ({a})' for n, a in sorted(found.items()))
    sys.exit(f'error: several devkits found, pick one with --devkit:\n{lines}')


def machine_args(devkit):
    import devkit_client
    return Args(
        machine=devkit,
        machine_name_type=devkit_client.MachineNameType.GUESS,
        login=None,
        http_port=devkit_client.DEFAULT_DEVKIT_SERVICE_HTTP,
    )


def connect(devkit):
    """Resolve the devkit and open an SSH session with the devkit key."""
    import devkit_client
    import paramiko
    try:
        return devkit_client._open_ssh_for_args_all(machine_args(devkit))
    except paramiko.AuthenticationException:
        sys.exit(f'error: {devkit} rejected our devkit key. Pair it first:\n'
                 f'  steamos-devkit-cli register --devkit {devkit}')
    except (OSError, paramiko.SSHException) as e:
        sys.exit(f'error: could not connect to {devkit}: {e}')


def sanitize_title(name):
    # Steam's create-shortcut rejects ids with e.g. '-', so keep to [A-Za-z0-9_]
    title = re.sub(r'[^A-Za-z0-9_]+', '_', name).strip('_')
    if not title:
        sys.exit(f'error: cannot derive a title name from {name!r}; pass --name')
    return title


def start_title(ssh, title):
    import devkit_client
    log.info('Starting %s', title)
    devkit_client._simple_ssh(
        ssh, f'python3 ~/devkit-utils/steam-devkit-rpc run-game gameid={shlex.quote(title)}',
        check_status=True)


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

def cmd_list(opts, listener):
    found = discover(listener, opts.discover_timeout)
    if not found:
        print('no devkits found')
        return 1
    for name, addr in sorted(found.items()):
        print(f'{name}\t{addr}')
    return 0


def cmd_register(opts, listener):
    import devkit_client
    devkit = pick_devkit(opts, listener)
    print(f'Requesting pairing with {devkit} - accept the prompt on the device if one appears...')
    a = machine_args(devkit)
    a.machine_name_type = devkit_client.MachineNameType.GUESS
    devkit_client.register(a)
    connect(devkit)  # verify
    print('Paired.')
    return 0


def cmd_deploy(opts, listener):
    import devkit_client
    import signalslot

    binary = os.path.abspath(opts.binary)
    if not os.path.isfile(binary):
        sys.exit(f'error: {opts.binary} is not a file')

    if opts.folder:
        folder = os.path.abspath(opts.folder)
        if not os.path.isdir(folder):
            sys.exit(f'error: {opts.folder} is not a directory')
        rel = os.path.relpath(binary, folder)
        if rel.startswith('..'):
            sys.exit(f'error: {opts.binary} is not inside --folder {opts.folder}')
        filter_args = list(opts.rsync_arg)
    else:
        # upload just the binary: include only that file from its directory
        folder = os.path.dirname(binary)
        rel = os.path.basename(binary)
        filter_args = [f'--include=/{rel}', '--exclude=*'] + list(opts.rsync_arg)

    if not os.access(binary, os.X_OK) and not binary.lower().endswith('.exe'):
        log.warning('%s is not executable locally; the upload sets +x on the device anyway', binary)

    runtime = opts.runtime
    if runtime == 'auto':
        runtime = 'proton' if binary.lower().endswith('.exe') else 'native'
    runtime_opt = devkit_client.RuntimeOptions[RUNTIMES[runtime]]

    title = sanitize_title(opts.name or os.path.splitext(os.path.basename(binary))[0])

    env_vars = {}
    for kv in opts.env:
        k, sep, v = kv.partition('=')
        if not sep or not k:
            sys.exit(f'error: --env expects KEY=VALUE, got {kv!r}')
        env_vars[k] = v

    devkit = pick_devkit(opts, listener)
    ssh, _, machine = connect(devkit)
    log.info('Connected to %s@%s', machine.login, machine.address)

    # Same as the GUI does on connect: refresh the helper scripts on the device.
    devkit_client.sync_utils(machine_args(devkit), machine)

    # Mirror the GUI's settings for the selected runtime.
    if runtime_opt in (devkit_client.RuntimeOptions.SteamPlay, devkit_client.RuntimeOptions.Proton_Experimental):
        set_keyval = ['steam_play=1', 'steam_play_debug=0', 'steam_play_debug_version=2019']
    else:
        set_keyval = ['steam_play=0']
    set_keyval.append(f'compat_tool={devkit_client.RUNTIME_ALIASES.get(runtime_opt, "")}')
    if opts.gdbserver:
        set_keyval.append('gdbserver=1')

    a = machine_args(devkit)
    a.__dict__.update(
        name=title,
        directory=folder,
        argv=[shlex.join([rel, *opts.args])],
        env_vars=env_vars,
        delete_extraneous=not opts.no_clean,
        skip_newer_files=False,
        verify_checksums=opts.checksum,
        filter_args=filter_args,
        steam_play_debug=devkit_client.SteamPlayDebug.Disabled,
        deps={},
        cancel_signal=signalslot.Signal(),
        force_appid=opts.force_appid,
        lepton_args='',
        set_keyval=set_keyval,
        restart_steam=False,
        use_mask_unmask=False,
        prevent_auto_repair=False,
    )
    log.info('Deploying %s as title %r (runtime: %s) to %s', binary, title, runtime, devkit)
    if not devkit_client.new_or_ensure_game(a):
        sys.exit('error: upload failed')
    print(f'Deployed {title!r} to {devkit}.')

    if not opts.no_start:
        start_title(ssh, title)
        print(f'Started {title!r}.')
    return 0


def cmd_start(opts, listener):
    devkit = pick_devkit(opts, listener)
    ssh, _, _ = connect(devkit)
    start_title(ssh, opts.name)
    print(f'Started {opts.name!r}.')
    return 0


def cmd_games(opts, listener):
    import devkit_client
    devkit = pick_devkit(opts, listener)
    connect(devkit)
    for game in devkit_client.list_games(machine_args(devkit)):
        print(game.get('gameid', game) if isinstance(game, dict) else game)
    return 0


def cmd_delete(opts, listener):
    import devkit_client
    devkit = pick_devkit(opts, listener)
    ssh, _, _ = connect(devkit)
    out, _, status = devkit_client._simple_ssh(
        ssh, f'python3 ~/devkit-utils/steamos-delete --delete-title {shlex.quote(opts.name)}')
    if status != 0:
        sys.exit(f'error: delete failed: {out.strip()}')
    print(f'Deleted {opts.name!r}.')
    return 0


def build_parser():
    p = argparse.ArgumentParser(
        prog='steamos-devkit-cli',
        description='Deploy and launch binaries on a SteamOS devkit (CLI for the SteamOS Devkit Client).')
    p.add_argument('-v', '--verbose', action='store_true', help='debug logging')
    p.add_argument('-q', '--quiet', action='store_true', help='only warnings and errors')

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('-d', '--devkit', default=os.environ.get('STEAMOS_DEVKIT'),
                        help='devkit mDNS name or IP/hostname (default: $STEAMOS_DEVKIT, '
                             'or the only devkit found on the network)')
    common.add_argument('--discover-timeout', type=float, default=8.0, metavar='SECS',
                        help='max time to listen for devkits via mDNS (default: 8)')

    sub = p.add_subparsers(dest='command', required=True)

    s = sub.add_parser('list', parents=[common], help='list devkits found on the network')
    s.set_defaults(func=cmd_list)

    s = sub.add_parser('register', parents=[common], help='pair this machine with a devkit (only needed once)')
    s.set_defaults(func=cmd_register)

    s = sub.add_parser('deploy', parents=[common],
                       help='upload a binary, add it to Steam on the device and start it',
                       description='Upload BINARY, register it as a Steam shortcut on the devkit and start it. '
                                   'Arguments after "--" are passed to the program.')
    s.add_argument('binary', help='program to run on the device')
    s.add_argument('args', nargs='*', help='arguments for the program (put them after --)')
    s.add_argument('-n', '--name', help='title name in Steam (default: binary file name without extension)')
    s.add_argument('-f', '--folder', help='upload this whole folder (BINARY must be inside it) '
                                          'instead of just the binary')
    s.add_argument('-r', '--runtime', choices=['auto', *RUNTIMES], default='auto',
                   help='how to run it (default auto: proton for .exe, native otherwise)')
    s.add_argument('-e', '--env', action='append', default=[], metavar='KEY=VALUE',
                   help='environment variable for the program (repeatable; same mechanism as the GUI, '
                        'only honored if the device\'s Steam client supports it)')
    s.add_argument('--no-start', action='store_true', help='upload only, do not start')
    s.add_argument('--no-clean', action='store_true',
                   help='keep remote files that no longer exist locally (default: delete them)')
    s.add_argument('--checksum', action='store_true', help='have rsync compare file contents, not just size/mtime')
    s.add_argument('--gdbserver', action='store_true', help='launch under gdbserver on the device')
    s.add_argument('--force-appid', default='', metavar='APPID', help='run as this Steam app id')
    s.add_argument('--rsync-arg', action='append', default=[], metavar='ARG',
                   help='extra rsync argument, e.g. --rsync-arg=--exclude=*.pdb (repeatable)')
    s.set_defaults(func=cmd_deploy)

    s = sub.add_parser('start', parents=[common], help='start a previously deployed title')
    s.add_argument('name', help='title name')
    s.set_defaults(func=cmd_start)

    s = sub.add_parser('games', parents=[common], help='list titles deployed to the devkit')
    s.set_defaults(func=cmd_games)

    s = sub.add_parser('delete', parents=[common], help='remove a deployed title and its Steam shortcut')
    s.add_argument('name', help='title name')
    s.set_defaults(func=cmd_delete)
    return p


def main():
    argv = os.environ.pop('_STEAMOS_DEVKIT_CLI_ARGV', None)
    argv = json.loads(argv) if argv else sys.argv[1:]
    opts = build_parser().parse_args(argv)

    level = logging.DEBUG if opts.verbose else logging.WARNING if opts.quiet else logging.INFO
    logging.basicConfig(level=level, format='%(message)s', stream=sys.stderr)
    if not opts.verbose:
        # zeroconf/paramiko are chatty
        for noisy in ('zeroconf', 'paramiko'):
            logging.getLogger(noisy).setLevel(logging.WARNING)
        # mDNS add/update chatter from the devkit client's service listener
        logging.getLogger('devkit_client').addFilter(
            lambda r: r.levelno >= logging.WARNING or r.funcName not in ('add_service', 'remove_service'))

    patch_known_hosts()
    zc, listener = start_zeroconf()
    try:
        code = opts.func(opts, listener)
    except KeyboardInterrupt:
        code = 130
    except Exception as e:
        if opts.verbose:
            raise
        print(f'error: {e}', file=sys.stderr)
        code = 1
    finally:
        zc.close()
    sys.exit(code)


if __name__ == '__main__':
    if '_STEAMOS_DEVKIT_CLI_ARGV' in os.environ or 'devkit_client' in sys.modules:
        main()
    else:
        # Parse locally first so --help and usage errors are fast and don't need the bundle.
        build_parser().parse_args()
        _reexec_inside_devkit_pyz()
