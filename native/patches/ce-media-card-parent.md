# CoreELEC video grid parent navigation

The standalone `ce-media-card-parent-series.json` pins the Kodi 21.3 source file
and the CE patch. The patch changes the insertion of the synthetic `..` item
in `CGUIMediaWindow::GetDirectory`. Kodi keeps its Back action, path history,
selection restoration, empty-list fallback and `filelists.showparentdiritems`
preference. A first visit to a matching grid starts at its first real item.

The patch applies only to the Videos window using `skin.bobbi.cinema` and a
nonempty `plugin://plugin.video.bobbi.library/` directory. The directory must
call `xbmcplugin.setProperty(handle, "Bobbi.MediaCards", "true")` before
`endOfDirectory`. The value is a string on the directory itself.

Eligible actions are `browse`, `catalog_search`, `emby_page`, `emby_search`,
`t4_site`, `t4_cat`, `t4_search` and `t4_detail`. A `pick` parameter preserves
normal parent navigation. Source indexes, management actions, widgets,
unmarked folders, other skins and other plugins retain Kodi's usual behavior.

## Offline checks

Run from the repository root with a matching CoreELEC Kodi source tree.
The optional compilation step uses a trusted local CMake compilation database
and the toolchain paths recorded in it.

```sh
python3 -B native/tests/check_ce_media_card_parent.py "$KODI_SOURCE" \
  --compile-db "$KODI_SOURCE/.armv8a-libreelec-linux-gnueabihf/compile_commands.json"
```

The check verifies the hashes, runs `git apply --check` in a temporary directory,
and compiles the original and patched branches against the same C++ test cases.
Omit `--compile-db` to run only these checks. With it, the check also compiles
the complete patched translation unit and verifies an ARM ELF32 relocatable
object. The temporary sources, test executables and object are discarded.

## Delivery

`COMPILED_NOT_LINKED` covers one translation unit. A release still needs to
rebuild `build/windows/windows.a`, link and qualify the target Kodi executable,
review its exact hash for the native ABI and CE boot checks, and deploy and
restart that executable. Existing installations keep their current navigation
when receiving only the skin and plugin update. Verify Back, restoration after
playback and filtering to zero results on the target build before release.
