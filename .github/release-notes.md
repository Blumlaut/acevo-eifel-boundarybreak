## Download

**[ACEVO-Eifel-BoundaryBreak.exe](https://github.com/Blumlaut/acevo-eifel-boundarybreak/releases/latest/download/ACEVO-Eifel-BoundaryBreak.exe)**

**[All releases](https://github.com/Blumlaut/acevo-eifel-boundarybreak/releases)** &nbsp;·&nbsp; **[Repository](https://github.com/Blumlaut/acevo-eifel-boundarybreak)**

Single-file Windows x64 executable, no Python needed. The `.sha256` attached below
matches the exe in this release.

<!-- VirusTotal: paste the scan link for the exe here once it is uploaded. -->

## What it does

Removes the artificial map border in Assetto Corsa EVO's **Eifel free roam**:

| Change | File |
| --- | --- |
| Deletes the red-striped border wall geometry | `content.kspkg` |
| Disables the out-of-bounds respawn | `AssettoCorsaEVO.exe` |

Both are applied together by the **Patch** button and undone by the same button
once it reads **Revert**.

## How to use it

1. Close Assetto Corsa EVO.
2. Run the exe. Windows asks for admin rights because the game lives in
   `Program Files`.
3. The game folder is detected from Steam; use **Browse...** if it is somewhere
   else.
4. Click **Patch**. The button turns into **Revert** once the files are patched.

Unsigned build, so SmartScreen may show a warning: **More info** → **Run anyway**.

If a revert cannot finish, the patcher tells you to restore the files with Steam:
right-click Assetto Corsa EVO → **Properties** → **Installed Files** → **Verify
integrity of game files**.

Backups of the original meshes are kept in
`%LOCALAPPDATA%\acevo-eifel-boundarybreak\backups`; the exe patch only ever
rewrites three bytes and restores them exactly.

## No donations

There is nothing to buy here and no Patreon. If the mod is useful to you,
donate to a local animal shelter instead.

## Prefer the scripts?

`boundarybreak.py` and `kspkg_patch.py` in the repository do the same thing from
the command line: `--status`, `--apply`, `--revert`, `--dry-run`.
