# steamos-devkit-cli

A command-line front end for Valve's **SteamOS Devkit Client**: upload a binary to a
Steam Deck (or other SteamOS devkit), register it as a Steam shortcut and start it.
It works like the GUI's *Title Upload* + *Start* buttons.

It doesn't reimplement the client. It runs inside the client's own bundled Python
environment and calls the client's library, so it uses the same SSH key, pairing,
upload (rsync) and launch code as the GUI.

## Setting up on a new computer

### 1. Prerequisites (Linux)

- **Steam**, with the **SteamOS Devkit Client** installed: Steam Library → *Tools* →
  "SteamOS Devkit Client" → Install.
- **Python 3.11 – 3.14** as `python3`. The client ships one bundle per Python version
  (`devkit-gui-cp311.pyz` … `cp314.pyz`), and the CLI picks the one that matches the
  `python3` running it.
- **rsync** and **openssh** (the client runs them for uploads).

```bash
# Arch
sudo pacman -S python rsync openssh
# Debian/Ubuntu
sudo apt install python3 rsync openssh-client
```

### 2. Install the CLI

```bash
git clone git@github.com:Timidger/steam-os-sync.git ~/src/steam-os-sync
mkdir -p ~/.local/bin
ln -s ~/src/steam-os-sync/steamos_devkit_cli.py ~/.local/bin/steamos-devkit-cli
```

Make sure `~/.local/bin` is on your `PATH`. Keep it a symlink: the script finds its
module through the link, and a `git pull` then updates the command.

If Steam isn't at `~/.local/share/Steam`, for example Flatpak Steam or another
library folder, point the CLI at the client:

```bash
export STEAMOS_DEVKIT_CLIENT_DIR=~/.var/app/com.valvesoftware.Steam/.local/share/Steam/steamapps/common/SteamOSDevkitClient
```

### 3. Pair with the Deck

On the Deck: *Settings → System → Enable Developer Mode*. Keep it on the same network
as this computer.

There are two ways to pair:

- **New pairing:**

  ```bash
  steamos-devkit-cli list        # should show e.g. "steamdeck  192.168.0.112"
  steamos-devkit-cli register    # accept the prompt on the Deck if one appears
  ```

  This creates the devkit key at `~/.config/steamos-devkit/devkit_rsa` if it doesn't
  exist yet. Running the GUI's *Register* once does the same thing.

- **Reuse an existing pairing:** copy `~/.config/steamos-devkit/devkit_rsa` and
  `devkit_rsa.pub` from a computer that's already paired. Keep the permissions at
  `0400`.

To check that pairing works: `steamos-devkit-cli games` lists the titles on the Deck.

## Usage

```bash
steamos-devkit-cli deploy ./mygame                         # upload just that binary, add to Steam, start it
steamos-devkit-cli deploy ./build/game.x86_64 -- --windowed --level 3   # program args after --
steamos-devkit-cli deploy ./build/game.exe -f ./build      # upload the whole folder; .exe runs under Proton
steamos-devkit-cli deploy ./mygame --no-start -n My_Game   # upload only, custom title name
steamos-devkit-cli start My_Game
steamos-devkit-cli games                                   # titles on the device
steamos-devkit-cli delete My_Game
steamos-devkit-cli list                                    # devkits on the network
```

- **Choosing the devkit:** if exactly one devkit is found over mDNS, the CLI uses it.
  Otherwise pass `-d <name-or-ip>` or set `STEAMOS_DEVKIT`.
- **Runtime:** `-r auto|native|proton|proton-experimental|slr1|slr3|slr4|slr4-arm64`.
  `auto` picks Proton for `.exe` and native for everything else.
- **Clean uploads:** remote files that no longer exist locally are deleted. Use
  `--no-clean` to keep them.
- **Title names:** only letters, digits and `_` are allowed, because Steam rejects
  e.g. `-`. The default is the binary's filename without its extension.
- **Global flags:** `-v` / `-q` go before the subcommand:
  `steamos-devkit-cli -q deploy …`.
- **`--env KEY=VALUE`:** uses the same mechanism as the GUI. Some Steam client versions
  on the device ignore it. If yours does, set the variables in a wrapper script instead.
