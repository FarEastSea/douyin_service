# Third-party notices

## Douyin mobile signature implementation

The signing primitives under `app/services/vendor/douyin_mobile_signer/`
come from [Ivan494/douyin-live-recorder](https://github.com/Ivan494/douyin-live-recorder/tree/64aaf0a3cb8ab59640ee13cbb395897c6921b84c/src/signer)
at revision `64aaf0a3cb8ab59640ee13cbb395897c6921b84c`. The package retains the
upstream MIT license and uses the application's existing `cryptography`
dependency for AES.

## gallery-dl

The application installs `gallery-dl==1.32.19` from
[mikf/gallery-dl](https://github.com/mikf/gallery-dl/tree/v1.32.19).
Its package metadata declares **GPL-2.0-only**. This project's license does
not relicense that dependency. The Instagram runner directly imports its
extractor API; the compatibility boundary with this project's AGPL license
requires further review, as documented in [licensing notes](docs/licensing.md).

## Douyin A-Bogus implementation

`app/services/vendor/douyin_abogus.py` is derived from
`f2/utils/abogus.py` in
[Johnserf-Seed/f2](https://github.com/Johnserf-Seed/f2),
revision `7dab3e2ffffaa2535834d28fca99dbc2e89fa9d3`.

- Upstream author: Johnserf-Seed/f2
- License: Apache License 2.0
- Upstream source file SHA-256:
  `82CC97B63AAB2AC80A5C312FE52850CCC74D6FDFFE6EDAEE4E58ADD14083A3C3`

The upstream attribution and license notice is retained in the derived file.
The complete license text is available at
<https://www.apache.org/licenses/LICENSE-2.0>.

`app/services/vendor/douyin_mstoken_bootstrap.py` contains the Douyin
`msToken` bootstrap request constants from `f2/conf/conf.yaml` at the same
upstream revision. The application implements its own bounded cache,
invalidation and retry lifecycle around that public Apache-2.0 contract.

## Douyin Web signature implementation

`app/services/vendor/douyin_websign.py` is derived from
`src/dtk/signing/native/websign.py` in
[Evil0ctal/Douyin_TikTok_Download_API](https://github.com/Evil0ctal/Douyin_TikTok_Download_API),
revision `9fa3e5406694c80ec0a97399f410948f130d0f9e`.

- License: Apache License 2.0
- Purpose: generate the `x-secsdk-web-signature` required by Douyin's
  sign-protected Web API paths.

The upstream attribution is retained; the complete license text is available at
<https://www.apache.org/licenses/LICENSE-2.0>.

## Xiaohongshu isolated collector

Jenkins installs the separately isolated collector declared in `xhs-engine.lock`
from [Andy-SoulShell/xhs-downloader](https://github.com/Andy-SoulShell/xhs-downloader).
The collector is not copied into this repository and does not share this
application's Python environment.

- Upstream revision: `cc2bb34036acb12f5a722c95af7bad53ec696d03`
- License: MIT License
- Network boundary: loopback HTTP only; the main application performs media
  persistence and task accounting.

The upstream license text remains in the installed source checkout. The source
and license can also be obtained from the repository link above.

`integrations/xhs_profile_collector.py` follows the public user-profile state
field contract exposed by that pinned revision. Its collection, validation and
bounded incremental-scan logic are implemented in this repository.
