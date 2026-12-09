## 🧪 Beta Release

Thank you for participating in this beta test! This version is still under active development and may contain instability or known issues. It is intended for testing purposes only and is not recommended for production use.

### 🆕 Changes since the first beta (2026-10-07)

- **Probability map (T key)**: while a board is open, press T to show the exact probability of each unopened cell being a mine, computed by the game's solver. Whether the map is shown by default can be set in the settings panel.
- **Seed menu**: COPY SEED / SAVE PROGRESS / LOAD SEED / SEED TOOLBOX. Copying now reports a real failure when the clipboard is unavailable, and an empty seed field is reported separately from a malformed one.
- **Probability display**: a non-zero probability below 0.01% is shown as `<0.01%` instead of `0.00%`.
- **MINES LEFT** follows the classic rule: mine count minus every flag you placed; over-flagging goes negative and turns red.
- **Settings panel**: four tabs (INDIVIDUATION / CONTROL / ANIMATION / TIP) covering background opacity, cell color, custom markers and blank-cell appearance (character or image), starfield density and size, and an ANIM FX switch for decorative motion.
- **Default background**: the packaged builds ship a plain-color background. The artwork used as the default background on the website is not included in the packages.
- **Licensing**: the code is dual-licensed (MIT, with the solver under AGPL-3.0). The full license texts, including those of the bundled third-party libraries, are now included in the packages.
- **Windows build**: now built against FreeType 2.15.0 (an earlier package had linked an older copy by mistake).

### 📦 Installation Instructions

1. Download the `.dmg` or `.zip` file (extract if using `.zip`).
2. Double-click to open, then drag the application into the `Applications` folder.
3. If you see an "Unable to verify developer" warning on first launch, go to `System Settings → Privacy & Security` to allow it, or follow the instructions in `使用说明.txt` to run it via Terminal.

For Windows users:

1. Download the `.zip` file and extract it.
2. Double-click the `.exe` file to run.

### 🐛 Issue Reporting

If you encounter crashes, unexpected behavior, or other issues, please submit feedback via the **Issues** tab in this repository. Please include as much of the following information as possible:

- macOS or Windows version
- Steps to reproduce the issue
- Screenshots, screen recordings, or log files

### ⚠️ Important Notes

- Data from this beta version may not be compatible with future stable releases.
- Do not use in production environments.
