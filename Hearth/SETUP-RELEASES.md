# Publishing Hearth to your friends (one-time setup, ~10 minutes)

You need a free GitHub account. GitHub hosts the download, the website and the update notices.

1. Create a **public** repository on github.com (for example `hearth`).
2. Run `py set-repo.py YourName/hearth` in this folder.
3. Install Git for Windows, then in this folder run:
   `git init`, `git add -A`, `git commit -m "Hearth"`, `git branch -M main`,
   `git remote add origin https://github.com/YourName/hearth.git`, `git push -u origin main`.
4. On GitHub: **Settings → Pages → Build and deployment → Source: GitHub Actions**. Your site appears at `https://YourName.github.io/hearth/`.
5. On GitHub: **Settings → Actions → General → Workflow permissions → Read and write**.
6. Run `release.bat`. GitHub builds `HearthSetup.exe` and publishes it. Send your friends the site link.

## Every time you change something
1. Extract the new zip over your Hearth folder (it already has the new version number and changelog).
2. Double-click `publish.bat`.

That's it. It uploads the changes and starts the build; about 5 minutes later the website shows the new version and everyone with Hearth is asked to update (Update now / Later).

If you make your own edits: raise `VERSION` in `common.py` and add a `## <version>` section at the top of `CHANGELOG.md` first.

## CurseForge without a key for every user
CurseForge lets an app ship its own key, but only one that CurseForge has approved for that app. A personal key from console.curseforge.com must not be shared, so never put yours in here.
1. Apply for a key for Hearth: https://support.curseforge.com/support/solutions/articles/9000208346 (a form; CurseForge reviews it and emails the key).
2. On GitHub: **Settings > Secrets and variables > Actions > New repository secret**, name `CF_APP_KEY`, value = that key.
3. Release as usual. The build puts the key in the app; it is never stored in the code. Without the secret, Hearth asks each user for their own key, as before.

## Making the installer yourself (optional)
Install Inno Setup 6 (free), then run `build-installer.bat`. Result: `installer-out\HearthSetup.exe`.

## Good to know
- The installer is not code-signed, so Windows SmartScreen shows "Windows protected your PC" (More info → Run anyway). Some antivirus tools flag unsigned PyInstaller apps; a code-signing certificate is the real fix.
- The Windows installer, GitHub workflows and desktop shortcuts were written without access to a Windows machine – if a step fails, send me the error text.
