# CI matrix (SDM845)

`lawrun-matrix-sdm845.yml` rebuilds the same DTB set the Station script produces, but in CI, so a
release can be checked against the Station's output without a local machine.

- One kernel build (`LawRun_defconfig`, `Image.gz`), then 24 dtb passes, one per installer
  combination.
- Slot digits follow the installer: `a` = partition type (0 = SystemExt off, 1 = SystemExt on,
  2 = dynamic), `b` = thermals, `c` = GPU, `d` = charging.
- The source is restored after every slot (`git checkout -- .`), so a slot can never leak its edits
  into the next one.
- Patches live in `.ci/patches/` so the run needs no access to the private Station repo. They are
  copies of the Station's `Script/Build/Patches` files; when a Station patch changes, copy it here in
  the same commit.
- Run it from Actions > "LawRun matrix (sdm845)" > Run workflow. It uploads `Image.gz`, the 24 `dtbs/`
  folders and `build.log`.
