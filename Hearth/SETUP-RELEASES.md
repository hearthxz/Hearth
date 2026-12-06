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
1. Raise `VERSION` in `common.py` (for example 2.1.0 → 2.1.1).
2. Add a `## 2.1.1` section at the top of `CHANGELOG.md` – this becomes the update message people see.
3. Run `release.bat`.

People who already have Hearth are asked the next time they open it (Update now / Later). The website's download button and version always show the newest release.

## Making the installer yourself (optional)
Install Inno Setup 6 (free), then run `build-installer.bat`. Result: `installer-out\HearthSetup.exe`.

## Good to know
- The installer is not code-signed, so Windows SmartScreen shows "Windows protected your PC" (More info → Run anyway). Some antivirus tools flag unsigned PyInstaller apps; a code-signing certificate is the real fix.
- The Windows installer, GitHub workflows and desktop shortcuts were written without access to a Windows machine – if a step fails, send me the error text.
