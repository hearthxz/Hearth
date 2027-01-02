# Hearth

Modded Minecraft launcher with built-in home servers.

- **Library** - your instances: Modrinth / CurseForge packs, or your own (any version, Vanilla / Fabric / Quilt / Forge / NeoForge)
- **Play** - one click. By default Hearth prepares your instance and opens the official Minecraft Launcher (it handles sign-in, nothing to set up). Optional: Hearth's own sign-in launches the game directly. Mods or vanilla, Java downloaded automatically.
- **Mods** - installed mods (toggle / delete), a separate Server mods tab, and an Add mods browser (Modrinth, with required dependencies)
- **Server** - create a server from any instance, start/stop, console, server.properties editor, RAM sized to your PC
- **Account** - Microsoft sign-in, change skin (upload, import from a username, saved library), capes
- **Settings** - Java, default RAM, parallel downloads, JVM args, keys

## Run
    pip install pywebview        # optional: native window, lowest RAM
    python hearth.py

## Build the app
    Windows:      build.bat   ->  dist\Hearth\Hearth.exe
    macOS/Linux:  ./build.sh  ->  dist/Hearth
(`build-debug.bat` keeps a console window to see errors.)

## Hearth's own sign-in (optional - only for changing skins in Hearth / launching without the official launcher)
Mojang only lets *approved* apps sign players in, so Hearth needs its own free Client ID:
1. https://portal.azure.com -> Microsoft Entra ID -> App registrations -> New registration
2. Name: Hearth. Supported account types: **Personal Microsoft accounts only**. Register.
3. Authentication -> **Allow public client flows: Yes** -> Save.
4. Copy the *Application (client) ID* into Hearth (Account page, or Settings).
5. Submit the ID for approval at https://aka.ms/mce-reviewappid (reviews take days to weeks).
   Until it's approved, sign-in stops with "Invalid app registration".
Do not reuse another launcher's ID - those belong to their projects.

## CurseForge
Free API key from https://console.curseforge.com -> Settings. Modrinth needs nothing.

## Data
Everything lives in ~/.hearth (instances, shared game files, skins, config).
Account tokens are stored in ~/.hearth/accounts.json (owner-only permissions where supported).


## What's new
- **Play your way** – first time you press Play, choose Minecraft Launcher, Offline (just a username) or Hearth sign-in. Change it any time in Settings. Offline is for singleplayer, LAN and offline-mode servers; you still need to own the game.
- **Themes** – Settings > Appearance: accent colour (presets or any colour) and Dark / Black / Light.
- **Smoother UI** – animated pages, toasts and real download progress bars.
- **No CurseForge key needed** – download a CurseForge `.zip` (or Modrinth `.mrpack`) and use *Import pack* / *Import file*. Browsing CurseForge inside Hearth still needs a free key; Modrinth never does.
- **Extras** – check/update mods, world backups, duplicate instance, playtime.
- **Launch animation** – animated splash on start.
- **More customisation** – fonts, interface size, preset or your own background image (with darken/blur).
- **CurseForge key** – Discover > CurseForge has a guided box that tests the key before saving it.
- **Liquid glass look** – animated glass panels over soft moving light. Settings > Appearance has a *Solid* look, and Settings > Performance a *Reduced effects* switch for slower PCs.
- **Servers that look after themselves** – if a server stops because of a mod, its memory, Java or a used port, Hearth repairs it and tells you when to start it again. Automatic backups and restarts are on the server's Resources page.
- **Server** – EULA is accepted with one click on the server page; Properties has switches for online mode, whitelist, PvP, hardcore, mob spawning and more (saved instantly).
- **Your own instances** – Add mods tab searches Modrinth *and* CurseForge (needs the free key) and takes dropped `.jar` files. Library > Import can also copy instances from the CurseForge app or Prism/MultiMC.
- **Endless lists** – Discover and Add mods keep loading as you scroll; sort by popular/updated/newest and filter by Minecraft version.
- **Downloads tab** – everything Hearth fetches shows up with progress; pause, resume or cancel any of it (also from the pop-up notifications). Cancelling cleans up half-installed packs.
- **Project pages** – click any modpack or mod to read its full description, screenshots and details (like Modrinth / CurseForge) before installing.

### 2.1.0
- Right-click (or ⋯) on an instance: play, open folder, rename, duplicate, desktop shortcut, delete.
- Windows installer + website + update prompts: see `SETUP-RELEASES.md`.

### 2.1.1
- One-click `publish.bat` for releases.

### 2.2.0
- Settings → "When Minecraft has started": keep open / minimize / close Hearth.

### 2.3.0
- Home screen, live server dashboard (RAM/CPU/ping/players), status bar, Ctrl+K palette, library search/sort/list view.

### 2.4.0
- Discord activity (Settings > Discord activity, off by default): show the pack you play or browse on your Discord profile. Needs a Discord Application ID, see CHANGELOG.
