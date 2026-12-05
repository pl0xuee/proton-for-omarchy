# Proton for Omarchy

A Proton VPN control panel for the Omarchy bar: one-click connect, a fast server browser with Secure Core, NetShield, Kill Switch, Port Forwarding, Split Tunneling and Custom DNS, plus in-app sign-in with 2FA and security keys. It follows your Omarchy theme, font and spacing live, and every action works from the keyboard.

## Requirements

- Omarchy 4.5 or newer
- Proton VPN's Linux libraries: `proton-vpn-gtk-app` or `proton-vpn-cli` (they provide `python-proton-vpn-api-core`, the NetworkManager backends and the keyring integration)
- `wl-clipboard`, for copying the IP address and forwarded port
- Optional, for Split Tunneling: `sudo systemctl enable --now proton.VPN.service`

Omarchy's plugin installer does not install system packages, so the plugin ships a helper that does. All packages come from Arch's official `extra` repo.

## Install

```sh
omarchy plugin add https://github.com/pl0xuee/proton-for-omarchy.git --enable
~/.config/omarchy/plugins/pl0xuee.proton-for-omarchy/scripts/install-deps.sh
```

`install-deps.sh` installs `proton-vpn-cli` and `wl-clipboard` if they are missing, and asks before enabling the Split Tunneling daemon (`--yes` enables it without asking). If you skip it, the panel shows an **Install requirements** button that runs the same script in a terminal, then picks up the libraries on its own once they are installed.

Or from a checkout:

```sh
scripts/install-local.sh            # copies runtime files, rescans, enables in the right section
scripts/install-local.sh --no-enable
```

## Update

`omarchy update` updates Proton's packages but not plugins. To get a new version of this plugin, run:

```sh
omarchy plugin update pl0xuee.proton-for-omarchy && omarchy-restart-shell
```

The restart loads the new panel files. When a new release is out, the Home tab shows **Proton for Omarchy x.y.z is available**. Its **Update** button runs the command above in a terminal, which shows the changes and asks before applying them. If you installed from a checkout with `scripts/install-local.sh`, run that script again instead. You can turn the check off with `checkForUpdates`, or under Settings.

## Remove

1. Optional: sign out under **Account** first. This ends the plugin's Proton session and deletes it from the system keyring.
2. Remove the plugin. This unloads it, takes it off the bar and deletes its folder:

   ```sh
   omarchy plugin remove pl0xuee.proton-for-omarchy
   ```

3. Optional: delete the favorites and history file, and any backups of it, with `rm -f ~/.config/omarchy/proton-for-omarchy-state.json*`.
4. Optional: if you installed Proton VPN only for this plugin, run `sudo systemctl disable --now proton.VPN.service` and `sudo pacman -Rns proton-vpn-cli`.

The plugin edits no system files itself. Its own writes are the favorites file above (with a small `.lock` file next to it, plus a `.corrupt` backup if it ever finds that file damaged; clearing or turning off connection history deletes those backups too (including any favorites in them), since they can hold old history. A small `.history-clear-pending` file (empty, or holding only when history was turned off, as `off <time>`) marks a history deletion that has not finished yet, so it is retried even after a restart, and is removed once it succeeds; if the config folder cannot be written, the same marker goes to `$XDG_RUNTIME_DIR` instead, where it lasts until you log out) and three small per-session markers in `$XDG_RUNTIME_DIR` (startup connect; when the current connection started and whether it may be saved to history; and the NetworkManager ID of the last tunnel the plugin started, so signing out disconnects only that one), which are cleared at logout. Proton's library, which the plugin runs, also writes what the Proton app writes: the connection record in `~/.cache/Proton/VPN/connection_persistence.json` and NetworkManager connections for the tunnel and the kill switch (a **Permanent** kill switch is kept as a NetworkManager connection that comes back at every boot). To keep another client's connection record safe from Proton's clean-up, the plugin may briefly move it aside to a `.tmp` file next to it, with a `.journal` file noting what it is, and puts it back by itself, even after a crash or restart; a `proton-for-omarchy-records.lock` file in `$XDG_RUNTIME_DIR` keeps two plugin processes from doing that at once. Proton VPN settings (protocol, NetShield, Kill Switch and the like) are Proton's own `~/.config/Proton/VPN/settings.json`, shared with the Proton app. Removing the plugin keeps that file, and signing out of the plugin keeps it too, so the Proton app still works.

## Permissions and system changes

The plugin itself never runs `sudo`, `pkexec` or a package manager, and installs nothing when it loads. Root is only involved in steps you run yourself:

- `scripts/install-deps.sh` installs the two packages listed under Requirements, only if they are missing, with `omarchy-pkg-add` (or `sudo pacman -S --needed` when that is not available). Nothing is downloaded from outside Arch's official repos. It then offers to enable Proton's `proton.VPN.service` daemon, which only Split Tunneling needs, and does so only if you say yes or pass `--yes`. The panel's **Install requirements** button runs this same script in a visible terminal.
- `scripts/install-local.sh` copies the plugin's own files into `~/.config/omarchy/plugins/` and enables it. It needs no root.
- The `sudo systemctl enable --now proton.VPN.service` command shown in the panel is a hint for you to copy; the plugin does not run it.

Neither script edits sudoers, system configuration or anything outside the plugin's folder and the packages above.

## Using it

| In the bar | Action |
|---|---|
| Left click | Open or close the panel |
| Right click | Connect to the fastest server, or disconnect |
| Middle click | Refresh status and server loads |
| Hover | Status, server, VPN IP, protocol and time connected |

The panel has four tabs: **Home** (status, quick actions, security, favorites and recents), **Servers** (search, filters, then country → city → server), **Settings** and **Account** (plan, upgrade, system health and connection history).

- **Profiles**: while connected, **Save this connection as a profile** on Home stores it under a name of your choice. Press `n` on a favorite to rename it, or on a recent to save it with a name. Profiles keep what you connected to (for example "fastest in Switzerland" or "fastest P2P"), not the protocol or other settings.
- **Ping sort**: inside a city or Secure Core list, the sort button gains **Ping**. It times a TCP connection to the 30 least-loaded servers and lists them fastest first. While you are connected the times are measured through the VPN, so treat them as a rough guide.
- **Connection history**: Account → **Connection history** lists your last 30 connections with duration and data used. Turn it off under Settings, which also clears it.
- **Kill Switch**: Proton's kill switch covers the whole machine, every Linux user included. **On** blocks traffic outside the VPN while connecting, and if the connection drops. **Permanent** also blocks it whenever no VPN is up, from boot on, until it's turned off; turning it off, here or in the Proton app, removes it for everyone on the machine.
- **Languages**: the panel follows the language set under Omarchy's Setup → Language. It ships English, Danish, Dutch, French, German, Italian, Japanese, Korean, Polish, Portuguese (Brazil), Simplified Chinese, Spanish (Mexico) and Swedish.

| Key | Action |
|---|---|
| `1` to `4` | Switch tab |
| `j` / `k`, arrow keys | Move the cursor |
| `h` / `l` | Go back or drill in on Servers, step through segmented controls |
| `Enter` / `Space` | Activate |
| `t` | Connect to the fastest server, or disconnect |
| `r` | Refresh |
| `/` | Search servers |
| `s` | Switch to the fastest other server, with fresh loads (Home, while connected) |
| `c` / `p` | Copy the VPN IP or forwarded port (Home) |
| `f` | Favorite the highlighted country, city, server or recent |
| `n` | Rename a favorite, or save a recent or the current connection as a named profile (Home) |
| `x` / `Delete` | Remove a favorite, app, IP or DNS entry |
| `Ctrl+j` / `Ctrl+k` | Reorder custom DNS servers |
| `Esc` | Close a dialog, clear search, go up a level, then close |
| `Tab` | Move to the next bar panel |

## Scripting

```sh
omarchy-shell pl0xuee.proton-for-omarchy toggle
omarchy-shell pl0xuee.proton-for-omarchy toggleConnection
omarchy-shell pl0xuee.proton-for-omarchy connectFastest
omarchy-shell pl0xuee.proton-for-omarchy switchFastest   # leave a slow server for the fastest other one
omarchy-shell pl0xuee.proton-for-omarchy connectCountry CH
omarchy-shell pl0xuee.proton-for-omarchy disconnect
omarchy-shell pl0xuee.proton-for-omarchy status     # e.g. "Connected: CH#12 (Zurich, CH) 203.0.113.42"
omarchy-shell pl0xuee.proton-for-omarchy refresh
```

## Widget settings

Set these from the panel's Settings tab, or in the bar widget settings:

- `connectOnStartup`: `off`, `fastest` or `last`. Connects once per login session when you sign in to your desktop, retrying for about a minute while the network comes up. Shell reloads never reconnect, and a tunnel that is already up is never replaced, whichever Proton client started it. The plugin checks Proton's tunnel device, `proton0`, throughout the connection's set-up: before and after waiting for the network, after fetching the certificate, before turning on the kill switch, and in the same step that would activate the tunnel. If another client's tunnel comes up during the set-up, the plugin removes the connection profile it was adding. It leaves that client's kill switch, split tunneling and connection record as they are. This also holds when the connect is cancelled or fails part-way: each tear-down step checks again for another tunnel first, unless NetworkManager has already accepted the plugin's own activation (from then on, `proton0` is the plugin's own tunnel). If NetworkManager is still answering the activation request, the step waits for its answer first. Without an answer within 10 seconds, a `proton0` that is up is treated as the other client's and left alone. A running Proton VPN app counts as another client even before its tunnel exists, because it can turn on the shared kill switch first. So does a running Proton VPN CLI command, `protonvpn status` included, since each one starts Proton's connector, which can reset the kill switch; only its help doesn't count. Connect at login doesn't start while another client is running, and if one starts during set-up, the plugin stands down in the same way. If Proton had already turned the kill switch on for the plugin's connection by then, the kill switch stays on, since it may be the other client's by now. Traffic stays blocked rather than exposed until you connect, here or in that client, and the plugin shows a notification saying so.
- `showCountryCode`: show the country code next to the icon while connected
- `connectedIconTint`: `accent`, `foreground` or `semantic` (the theme's green)
- `showNotifications`: desktop notifications on connect, disconnect and errors (sent by the backend over D-Bus, so their text never appears in process arguments; always transient, so the shell never keeps them, or the server names in them, in its notification history)
- `bandwidthPolling`: live traffic speed while the panel is open
- `autoRefreshServers`: refresh server loads in the background
- `checkForUpdates`: check GitHub for a newer release twice a day (default on)
- `connectionHistory`: keep a local history of your last 30 connections (default on; turning it off clears it)
- `showSponsorLink`: show the small Sponsor link in the panel footer (default on)

## Privacy and security

- Your Proton session lives only in the system keyring, managed by Proton's own libraries. The plugin keeps its copy under its own keyring service, `proton-for-omarchy`, base64-encoded (prefixed `proton-for-omarchy:b64:`): gnome-keyring mangles the line breaks in Proton's session when the keyring has no password, as Omarchy's default keyring does, and that can make the whole keyring unreadable after its next restart, for every app. You sign in to the plugin on its own, so it has its own Proton session, separate from the official Proton VPN apps' session under Proton's shared `Proton` service. The plugin never reads that session and never changes it. Two clients sharing one session would sign each other out, because each refresh replaces the session's refresh token. Signing out of the plugin ends only the plugin's session, removes only its own keyring entries, and leaves the Proton app signed in. A session that version 1.1.11 left under Proton's shared service is copied into the plugin's own and never deleted there, since another client may write its own session to that slot at any moment. Proton's own reader drops it as unreadable. A digest of what was copied is noted before the copy and stays only while that leftover does, so a sign-out, including one made under 1.1.12, is never undone by copying it again. It disconnects only a tunnel the plugin itself started. A tunnel the plugin picked up from another client is never taken for its own, however long the panel has shown it. Proton's libraries also pick up a tunnel the Proton app started, from the connection record they share, and that tunnel stays up (you can still disconnect it from the panel). Passwords, 2FA codes and security key PINs travel only over a private pipe to the backend. They never go into command lines, environment variables, files or logs, and the panel clears them on submit, on error and on close.
- Apart from Proton, the plugin's only network request is the optional update check: an anonymous HTTPS request to the GitHub releases API, from which it reads only the version tag. Turn it off with `checkForUpdates`. There are no IP lookups. The VPN IP shown comes from Proton's connection details or server list, and your real IP is never displayed.
- Proton VPN clients share the kill switch, IPv6 leak protection, split tunneling, settings and the connection record, and Proton's library changes them on its own at times. The kill switch and IPv6 leak protection cover the whole machine, every Linux user and root included. The others belong to each Linux user and are shared with that user's Proton app and CLI. The plugin leaves another client's alone:
  - **Start-up.** Proton's connector resets all of them when it starts with no connection on record. The plugin starts it with every shell start, whatever `connectOnStartup` is set to. While a Proton VPN tunnel is up or another Proton VPN client is running (the app, or a CLI command), the start leaves them as they are, since that client may be connecting with its kill switch already on. It also leaves a kill switch alone when nothing shows whose it is (see below). If that leaves a kill switch on with no tunnel up, so traffic is blocked, the plugin shows a notification.
  - **Another client's connection.** When the start finds a connection on record that the plugin didn't start, Proton's connector follows it. The plugin's automatic steps leave it alone, whether or not that client is still running (the CLI exits once connected). That covers the start, the clean-up when it ends, settings and certificates, and connecting when you log in. Disconnecting or replacing that tunnel from the panel cleans up after it, but only when that client isn't running to do it itself. That cleanup also runs when the tunnel ends after a cancelled or timed-out request.
  - **A kill switch left on.** If another client's tunnel drops, its kill switch stays on, as a kill switch should, and the panel shows **Disconnected** while traffic is blocked. This holds across shell restarts too. The plugin treats a kill switch or IPv6 leak protection as that client's when all of these are true: it is still in place, Proton's connection record names a connection the plugin didn't start, and that record was written during this boot. A record from this boot that can't be read, or that names no connection and wasn't saved by the plugin, counts as that client's too. While it does, saving an unrelated setting doesn't remove it; the setting applies from your next connection. Connecting when you log in stands down with a notification. To clear it, connect from the panel or in that client, or change the Kill Switch setting in the panel while that client isn't running.
  - **Settings.** Proton's library reads the settings file once and keeps it in memory, but the Proton app and CLI write that same file. Saving a setting in the panel reads the file afresh first, so a change made there meanwhile, such as turning the Kill Switch off, is never written back over or applied again. A change that has to disconnect first reads the file again after the disconnect, so nothing saved while it was disconnecting is lost either.
  - **A kill switch with no connection on record.** Proton's kill switch belongs to the whole machine, but its connection record belongs to each Linux user. A client run by another Linux user, or as root, can have its kill switch on while it connects or is connected, and it never writes your record. So when a kill switch or IPv6 leak protection is in place with no connection of this boot on record, the plugin leaves it alone. That covers the start, saving an unrelated setting and connecting when you log in, and your Kill Switch toggle too, since nothing shows that it's yours. The one exception is the full permanent kill switch while your Kill Switch setting is **Permanent**. Proton brings that one back at every boot before any connection, so it's taken as yours. A record naming the plugin's own connection doesn't vouch for a kill switch while your setting is **Off**, because Proton keeps one then only while a connection is being set up or switched. If one appears while Connect at login is still setting up, before its own kill switch is on, it stands down as well. A kill switch whose own clean-up stood down, because another client was running at the time, can end up here too. To clear a kill switch that is yours, connect from the panel and then disconnect.
  - **Another client replacing the plugin's tunnel.** When the app or a CLI command takes down the plugin's own tunnel to connect, Proton's clean-up of the plugin's connection is left to that client while it runs. Otherwise it would remove the kill switch that client has just turned on. The same applies once Proton's connection record has been rewritten for a different connection after the plugin's connection appeared. This catches the case where another client connected and the CLI has already exited, because the record, kill switch and split tunneling then belong to that connection. From then on, no step for the plugin's connection changes them: not its clean-up (including the plugin's own disconnect), a saved setting, a certificate, or a failed connection rewriting the record. This is checked again before each shared change, so a takeover between two steps of one clean-up stops the rest of it. After the plugin removed its own connection's record, a Proton VPN tunnel that is still up, or another Proton VPN client that is running, counts as another client's connection whose record isn't written yet: the app or a CLI command may be connecting, with the kill switch already on. The rest of the clean-up then leaves the kill switch, IPv6 protection and split tunneling as they are, and the plugin shows a notification that the kill switch stays on, blocking traffic, until you connect here or in that client. A server switch is the plugin's own and isn't affected. The same care applies when a connection ends or fails in two more cases. A connection of the plugin's that failed before Proton set it up (a timeout, or an activation that was refused) has no connection record of its own, so while another client is active, its clean-up, a failed connection's record and saved settings leave everything as it is. And when the record named another connection from this boot when the plugin's connection began (a tunnel the plugin's connector didn't know about), that record and the protections stay while a tunnel is up or another client runs. A record that was already there, such as one left from before a reboot, never stops a clean-up. Proton rewrites the record in place, so another client saving its connection can leave it empty or half-written for a moment. The plugin then reads it again, and while it still can't be read, the step leaves everything alone. This holds even if the record was already unreadable when the plugin's connection appeared. A record that has stayed unreadable for over a second isn't being written, but was left broken (for example, by a client killed mid-write). Proton reads that as no record, but the plugin can't tell whose it was, so it still leaves everything alone. A record that broke after the plugin's connection appeared was written by another client, and one from this boot that was already broken is unknown too. Only a broken record from before this boot never blocks the plugin's own clean-up, and even then not while another Proton VPN client is running or a tunnel is up. A complete record that names no connection, which a connect that failed early saves, counts the same unless it is still exactly the plugin's own write. The plugin writes that record itself, as Proton would, plus one extra key holding a random value, which Proton's reader skips. It notes that write's fingerprint before writing. Any other ownerless record leaves its owner unknown, including one another client wrote that otherwise looks identical. Every record write and removal the plugin makes is checked at the write itself, not on an earlier look at the file. A write swaps the plugin's record in for the current one in a single step and then looks at the record it replaced. A removal moves the record aside in a single step and looks at that. If it was another client's (saved after the plugin's check, or its own failed connect's), it goes straight back, and a save that client made meanwhile is the one kept. That save replaces the record set aside only once it reads back as a complete record. A client writes the record in place, so it can be empty or half-written for a moment, or for good if that client is stopped midway. Until then, the record set aside (the last complete one) stays with its journal. If that client removes its save instead, the record stays removed, as with any removal. A file at the path that isn't a regular file (a link, a FIFO) is never taken out. The plugin replaces or removes only its own record, the record as it was when its connection appeared, or one from before this boot. The plugin's record keeps exactly the access of the one it replaces: its owner, group, ACL, other extended attributes and mode. No other user can open the plugin's new file before it has that access. A record another client writes while the plugin's is in place is the one kept, exactly as that client wrote it, owner and permissions included. It stays set aside, never deleted, until it's confirmed back in place or replaced by a later write. A change to only its access (owner, group, mode, ACL or another extended attribute) or its timestamp leaves the record in place exactly as it is. A `touch` can't be told apart from the same bytes written again. The record it displaced holds the last bytes a client wrote, so it stays set aside until the record is written again. Where a record can't be read to tell which is which, nothing is moved or deleted: the record at the path stays the active one, whatever was set aside stays aside, and the next start tries again. A newer record goes back in place only over a record identified first, and only once it reads back as a complete record. Until then, the complete record in place stays. The same holds when the plugin undoes its own write: a record a client is still writing goes back over the plugin's only once complete, while one left broken (unchanged for over a second) goes back exactly as it was. Whatever a step leaves set aside is put back by itself as soon as it can be, not only at the plugin's next record step. The same goes for a record a previous run left aside, found at startup while a client is still writing it, or while another plugin process holds the record lock. A record another plugin process set aside is never touched while that process runs, and goes back by itself if it ends without putting it back. A process that started after the record was set aside is one that reused the pid, not its owner. A decision to replace or remove a record applies only to the exact file the plugin looked at: its bytes, timestamp and access. If a client writes into that file after the decision, through a handle it opened before the record was moved, the file is never discarded on the old decision. Whose it is gets checked straight away, and again at the next start if the shell stops first. The plugin's own record there just goes. Another client's record goes back in place once it's complete, unless a complete record written at the path since, or a removal, has superseded it. A record written on after it was set aside is superseded only by a write at the path that came after it, and a write at the same moment, which can't be told apart, keeps it. This holds for a record a removal took out too: a complete record put at the path before the last write into the one taken out never makes it go. A decision journaled by an earlier version, which holds no identity, is checked again the same way: only the plugin's own record goes. Reading the record never waits on what is at its path (a FIFO, a device, or a link to one) and never reads past a size no record reaches, so startup can't stall while it holds the record lock. The plugin's record writes and removals run one at a time, across its processes and with that clean-up. Each first puts back anything an earlier one set aside. While something set aside can't be put back yet, the plugin leaves the record as it is, so its own earlier write is never taken for another client's. If any of that can't be carried over, or the replaced record's access differed, the record stays as it was. Where the filesystem can't swap files in one step, the plugin leaves an existing record as it is. Before each swap or removal, the plugin notes what it is about to set aside. If the shell is killed midway, the next start puts back the record it displaced while the plugin's own is still there untouched, and keeps any write another client made since. A record another client removed meanwhile stays removed. The plugin also leaves everything alone while a record naming a connection has disappeared since the plugin's connection appeared and another Proton VPN client is running.
  - **Settings and certificates.** Proton applies a saved setting, and a refreshed certificate, to the kill switch, split tunneling and the current connection. While the plugin has no connection of its own up and another client is active (its tunnel is up, or it is running), these are left as they are. That includes the plugin's own Kill Switch change with the app merely open, because the app may be connecting with its kill switch already on. Saving a setting also never disconnects or replaces another client's tunnel, even a Kill Switch change that would otherwise ask to disconnect. The setting is saved and applies from the plugin's next connection. The panel shows **Applies on next connection** and a notification explains why.
  - **Detection.** To decide whether another client is running, the plugin compares process names in memory. Nothing is logged or kept. If the process list, the network devices or Proton's connection record can't be read, or a check fails, the plugin assumes another client may be involved and leaves everything as it is. Proton's kill switch is one for the whole machine, so a client run by another Linux user, or as root, counts too. This plugin run by another Linux user counts as well. A client the plugin doesn't recognise by name, such as a script of your own built on Proton's library, isn't seen while it runs; only the kill switch it leaves is. A process whose command line can't be read is taken as one, and so is every process on a system that hides other users' processes (`/proc` mounted with `hidepid`, unless you're in the group it exempts), or whenever the plugin isn't running in the host's own process namespace (a sandbox or container sees only its own processes, however complete its `/proc` looks). There, settings changed while disconnected, the Kill Switch included, are saved and apply from your next connection, and Connect at login stands down. Connecting from the panel stays yours to use. The network devices are read from the kernel only when the plugin runs in the host's own network namespace, which only the kernel's fixed number for it proves; anywhere else, NetworkManager, which Proton's tunnel and kill switch go through, is asked for its list over the system bus (read-only). If neither can say, any of Proton's devices may be up: the plugin's automatic steps leave everything as it is, and connecting from the panel is refused until they can be told. A panel connect also never takes over a Proton VPN tunnel that nothing on record names (another Linux user's, say), whether it's up when you connect or comes up while the connection is being set up.
- Ping sort opens a plain TCP connection to Proton servers' own addresses from the server list, and only when you pick it.
- Favorites, recents and the connection history (server, start and end time, data used) are stored in `~/.config/omarchy/proton-for-omarchy-state.json`, which is written atomically with `0600` permissions. Nothing in it leaves your computer.
- **Keep connection history** covers everything about where and when you connect: the history list and the recents on Home. With it off, neither is kept, and turning it off deletes both, including the connection that is up at the time. The choice is also saved in the state file, so a second backend (briefly running during a shell reload) never saves anything after another one turned history off. If the deletion cannot finish (for example the file is unreadable), Settings says so, nothing new is recorded, and it is retried, even after a restart, until it succeeds. With **Connect when you log in** set to the last server and history off, the plugin has no last server to use and connects to the fastest one.

## Troubleshooting

Open **Account → System health** for a check of NetworkManager, the keyring, the Split Tunneling service and the backend. **Copy report** puts the results on the clipboard.

- *"Proton VPN libraries" failing*: install `proton-vpn-gtk-app` or `proton-vpn-cli`.
- *Keyring errors*: install and unlock a Secret Service keyring, such as `gnome-keyring`.
- *Asked to sign in again after updating*: versions before 1.1.13 could use the Proton app's own session. Since 1.1.13 the plugin keeps a session of its own, so sign in once in the panel. The Proton app stays signed in.
- *Apps lost their saved logins after using an older version*: versions before 1.1.11 could leave Proton's session in a form that breaks a keyring without a password. If `journalctl --user -u gnome-keyring-daemon` says `keyring was in an invalid or unrecognized format`, update the plugin, back up `~/.local/share/keyrings/Default_keyring.keyring`, remove the `Password for 'proton-sso-account-…' on 'Proton'` entry from it, restart `gnome-keyring-daemon`, and sign in again.
- *Split Tunneling unavailable*: `sudo systemctl enable --now proton.VPN.service`.
- *The backend keeps stopping*: use **Restart backend**, then check `journalctl --user -b | grep proton-for-omarchy`.

## Development

```sh
scripts/verify.sh                 # unit tests, safety audit, qmllint, catalog sync, plugin validator
python3 scripts/extract_strings.py  # regenerate i18n/en.json from the English fallbacks in the QML
python3 scripts/check_translations.py  # every catalog: known keys, same %1 placeholders, plural forms
```

If the plugin is useful to you, you can support it on [GitHub Sponsors](https://github.com/sponsors/pl0xuee).

License: GPL-3.0-or-later.
