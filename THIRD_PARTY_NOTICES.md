# Third-party notices

Vibarr itself is licensed under the MIT Licence — see [`LICENSE`](LICENSE).

The container image bundles the following third-party components under their own licences.

## bgutil-ytdlp-pot-provider 2.0.2 — GPL-3.0

- Upstream project: <https://github.com/Brainicism/bgutil-ytdlp-pot-provider> (GPL-3.0).
- Installed from the pinned fork <https://github.com/bbilly1/bgutil-ytdlp-pot-provider> at commit
  `9b8f5e8d9a1eb936134eb995d6702716b895e1e4` (`#subdirectory=plugin`). The fork's 2.0.2 tree is the
  source that provides the `disable` extractor arg used when no provider URL is configured.
- Installed unmodified as an external pip dependency into `/opt/venv` in the image. No plugin source is
  copied into or linked into Vibarr's MIT source tree, and the plugin is not a Python dependency of the
  `vibarr` package.
- Licence text: GPL-3.0 — <https://www.gnu.org/licenses/gpl-3.0.html>.

## Deno 2.9.8 — MIT

- Project: <https://github.com/denoland/deno> (MIT).
- The binary is taken unmodified from the official `denoland/deno:bin-2.9.8` image and placed at
  `/usr/local/bin/deno`.

## yt-dlp-ejs 0.9.0 — Unlicense (with MIT and ISC parts)

- Project: <https://github.com/yt-dlp/ejs> (Unlicense; the prebuilt release wheels contain meriyah — ISC — and
  astring — MIT), <https://pypi.org/project/yt-dlp-ejs/0.9.0/>.
- Installed unmodified as an external pinned pip dependency (`yt-dlp-ejs==0.9.0`) into `/opt/venv` in the image
  alongside `yt-dlp==2026.12.06`. Nothing from this package is copied into or linked into Vibarr's MIT source
  tree, and it is not a Python dependency of the `vibarr` package.
