# Changelog

Every release needs a section here – its text becomes the release notes and the "update available" message inside Hearth.

## 3.2.0
- New look: the whole app is liquid glass, with soft moving light behind it and smoother animations. Prefer it plain? Settings > Appearance > Solid. Reduced effects still turns it all off.
- New app icon.
- New: servers repair themselves. If a server stops because of a missing, doubled or game-only mod, too little memory, the wrong Java or a port that's in use, Hearth fixes it and tells you when you can start it again. The switch is under Server > Resources.
- New: automatic server backups and a restart after a crash, both under Server > Resources.
- New: restore a world or server backup with one click. The server world it replaces goes to the trash, and singleplayer worlds come back as a copy.
- New: update a modpack to a newer version, or pick any version. Your worlds, settings and the mods you added stay.
- New: a Screenshots tab, and Play straight into a world.
- New: quick commands on the server page (time, weather, who is online and more) and a menu for each player.
- New: drop mods, modpacks and resource packs anywhere on the window. Importing from another launcher can bring your worlds along.
- New: servers for Quilt instances.
- Removed: startup sound, interface sounds and background music.
- Fixed: Discover ignored a search or a switch to CurseForge while it was still loading.
- Fixed: one failed load while scrolling replaced all results with an error, and the popular packs and version filter could stay empty until Hearth was restarted.
- Fixed: adding a mod could download a second copy of a mod the modpack already has, which stops the game.
- Fixed: one unavailable extra mod stopped the whole installation.
- Fixed: when a server restart failed, Hearth said nothing and the server stayed off.
- Fixed: a short Microsoft outage no longer signs you out.
- Fixed: menus and windows were cut off or misplaced with a larger interface size.

## 3.1.2
- Fixed: a server could say a mod is missing, while "Install" answered that it is already installed. The mod was in the game but not on the server; Hearth now copies it to the server. A mod whose file was deleted can be installed again too.

## 3.1.1
- Fixed: the mod check showed many errors on modpacks that are fine. Mods made for both Forge and NeoForge were called "made for NeoForge", mods bundled inside other mods counted as missing, versions such as 1.20.1-2.1.0 were read wrong, Embeddium was reported as clashing with itself, and some "incompatible with" warnings appeared for versions that aren't affected.
- Fixed: CurseForge rejected some API keys that were pasted correctly. Copying from the website sometimes adds invisible characters (or a label such as "API key:"), and those made CurseForge refuse the key or made Hearth show a strange error. Hearth now keeps only the key itself, also for keys saved earlier, so they work without pasting them again.
- Clearer messages when the problem isn't the key: too many requests, or a VPN or network that CurseForge blocks.

## 3.1.0
- New: Settings is split into real tabs. Only one section shows at a time, the search looks through all of them, and links such as "Java settings" open the right tab.
- Cleaner look on every page: calmer Install and Update buttons, quieter labels, consistent titles, sliders that match the theme, a smaller instance header and no repeated information.
- Discover: the category filter is a dropdown now, so all filters fit without scrolling.
- Fixed: some modpack files never downloaded (for example "[NEOFORGE] Wilder Wilds…" in Better MC) because their names contain spaces or brackets. Short internet hiccups are retried too. If a modpack is missing files, its page now says which and has a "Download them" button.
- Fixed: modded servers that stopped right after starting. Mods that only work in the game (Sodium, Iris, minimap extras…) are now left out of the server. If a server stops by itself, Hearth says why and offers the fix.
- Fixed: CurseForge modpacks put resource packs and shaders in the mods folder, where Minecraft can't see them. New installs sort them correctly; on existing ones use Mods > Move them.
- Fixed: "required mod isn't installed" warnings on NeoForge for mods that are bundled inside another mod.
- Fixed: mod updates. An update with the same file name was skipped, and one failed download stopped all the others.
- Fixed: extra Java arguments with Windows paths, and choosing another garbage collector such as ZGC, no longer stop the game from starting. Java tuning, window size and extra arguments now also apply when you play through the Minecraft Launcher.
- Fixed: "Not played yet" when you always play through the Minecraft Launcher.
- Fixed: restoring a deleted mod keeps its update information; duplicating an instance shows progress; two servers on the same port are refused with a clear message.
- Smoother: pages no longer flash or jump when something changes in the background, long mod lists react instantly, and scrolling is lighter with a background picture.
- Better looking: scrollbars, checkboxes and sliders follow the dark theme, Start / Stop buttons next to the server console, and fixes for small windows.
- Security: the app's local connection only accepts Hearth's own window, downloads are HTTPS-only, and updates are checked before they run.

## 3.0.4
- Fixed: when Windows Security blocked an update download, Hearth showed "[Errno 22] Invalid argument". It now says plainly that the antivirus blocked the installer, that your current version is untouched, and where to look (Windows Security > Protection history). Other downloads (mods, packs) show the same clear message.
- Fixed: Hearth's own update showed up as "Mod updates" in the downloads list. It's now called "Hearth update".
- Hearth.exe and the installer now carry full version details (product, company, description), which helps Windows Security and other antivirus tools recognise them.

## 3.0.3
- Fixed: the mod health check wrongly said "Minecraft will most likely crash" on popular modpacks such as Cobblemon, Fabulously Optimized and Vanilla Perfected. Some mods ship one file for several mod loaders; Hearth now only checks what that file needs on your instance's loader (for example, a Fabric instance no longer reports "needs neoforge").

## 3.0.2
- Fixed: the Install button on modpack cards in Discover was cut off in a normal-size window. Narrow cards now hide the update date so the button always fits.
- Smoother start: Hearth builds the first page behind the start screen and only shows it once it's ready, and the start animation is a little slower. Music and sounds start after it, so they don't make it stutter.
- The start sound is about half as loud.

## 3.0.1
- Fixed: you couldn't scroll any page in Hearth 3.0. Every page scrolls again with the mouse wheel and scrollbar.
- The filter panel in Discover and Library, the Settings menu and the instance tabs now scroll on their own when they are taller than the window, so every category and option can be reached.
- Fixed instance, Library, Discover and Settings pages being slightly wider than the window (sideways scrollbar) in small windows.

## 3.0.0
- All-new layout. Navigation moved to a top bar with search (Ctrl+K), a downloads button that shows live progress, music, settings and your account.
- New Home: a big stage for the instance you pick, with Play and its stats, and a dock of all your instances underneath. Activity and popular modpacks sit below.
- Library and Discover have a filter panel on the left: favorites, modded, vanilla, servers, updates, problems, groups, categories, Minecraft version and mod loader.
- Instance pages have tabs down the side: Overview, Mods, Add content, Worlds, Backups, Configs, Server and Settings.
- Downloads open as a drawer over any page, with speed, time left, pause, retry and Open.
- Settings and Account open full-screen. Press Esc to go back. Settings save as you change them and have a search box.
- Mod health check before launch: missing or disabled dependencies, wrong loader or Minecraft version, conflicts and duplicates, with one-click fixes. Missing dependencies are installed automatically.
- Per-mod updates, installing a specific mod version, and mod icons read from the mod files.
- Crash explanations: if Minecraft closes unexpectedly, Hearth tells you the likely reason.
- Backups: save an instance (or only its mods) and restore it as a copy. Back up single worlds. The Worlds tab shows each world's name, game mode and version.
- Config editor for mod configs. It checks JSON before saving and keeps the last 5 versions.
- Deleted mods and worlds go to a trash for 7 days, with Undo.
- Export an instance as a Modrinth .mrpack.
- Per-instance window size, fullscreen, join a server on start, JVM presets (Performance, Low memory), group, notes and color.
- Storage overview with safe cleanup of unused cache files.
- Fixed: reinstalling a modpack overwrote the existing instance. It now makes a new one.
- Fixed: settings could be lost when two changes were saved at the same moment.
- Fixed: games or servers could freeze when their log had non-English characters.
- Fixed: the server picked the wrong Java for newer Minecraft versions.
- Fixed: big modpacks no longer load fully into memory while installing.
- Fixed: CurseForge packs installed an older file instead of the main one.
- Fixed: plain-language error messages instead of raw errors (for example when a file is in use by the game).
- Faster and lighter: the library is cached, search caches are capped, and the app starts quicker.

## 2.4.0
- New: Discord activity. Show what you are playing or looking at in Hearth on your Discord profile (off by default; turn it on in Settings, Discord activity). Choose whether pack names, the elapsed timer, what you browse and hosted servers are shown. It never shows your username or IP address.
- Gameplay is shown when Hearth starts the game itself (Offline or Hearth sign-in). It can't be detected when you play through the official Minecraft Launcher hand-off.
- Discord activity needs Hearth to stay open, so with it on, "Close Hearth" after launch minimizes instead (this also keeps your playtime recorded).
- Discord must be running on the same PC; Hearth reconnects quietly if you start Discord later.

## 2.3.0
- New Home screen: continue playing, your stats and anything running right now.
- Live server dashboard: memory used, CPU, latency (ping), players online and graphs, updating every couple of seconds.
- A status bar shows running servers and games with their live numbers.
- Library: search, sort (recent, name, most played) and a list view. Cleaner instance cards with last played.
- Quick search and command palette: press Ctrl+K to jump anywhere, play an instance or start a server.
- Smoother card animations and polish across the app.

## 2.2.0
- New setting: choose what Hearth does once Minecraft has started – keep open, minimize, or close (it only minimizes if a server is running).
- Smoother, one-click release process for the maintainer.

## 2.1.1
- Faster releases for the maintainer (one-click publish). No changes to how Hearth works.

## 2.1.0
- Right-click any instance (or use the ⋯ button) to play, open its folder, rename, duplicate, add a desktop shortcut or delete it.
- Proper Windows installer with Start Menu and desktop shortcuts and an uninstaller.
- Hearth now offers updates when it starts. It always asks first and never installs on its own.
- New About section in Settings with "Check for updates".

## 2.0.0
- Downloads page with pause and cancel, project pages with full descriptions, endless scrolling in Discover, server EULA and properties toggles, themes, fonts and backgrounds.
