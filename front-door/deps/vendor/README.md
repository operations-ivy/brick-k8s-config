# Vendored for deps.brick.nozdormu.cloud

Served from the cluster so the page makes no outside requests.

| File | From | sha256 |
| --- | --- | --- |
| `d3-7.9.0.min.js` | `d3` 7.9.0 (npm, its tarball's sha1 checked), `dist/d3.min.js` | `f2094bbf6141b359722c4fe454eb6c4b0f0e42cc10cc7af921fc158fceb86539` |
| `d3-sankey-0.12.3.min.js` | `d3-sankey` 0.12.3 (npm, sha1 checked), `dist/d3-sankey.min.js` | `8286db5d6aa049cc6e8a546708943b79dfb4daaefb0ccf42af674ec0ee4c86be` |
| `js-yaml-5.5.0.min.js` | the timeline's copy (`front-door/timeline/vendor/`) | `02970a652376ad653ff069c606ee7440b0514f52ed94a98426cb52426c8e5a02` |
| `terminus-4.46.0-subset.woff2` | brick-games' Terminus 4.46 subset (ASCII), the theme's font | `8529209a74c0476817909c8597508fb52ed78c9e268d349ee55f6a3c8732d6c8` |

Licences: `LICENSE-d3` and `LICENSE-d3-sankey` (ISC), `LICENSE-js-yaml`
(MIT), `LICENSE-terminus` (OFL-1.1). All unchanged from upstream.

To update: download the new version, check the registry's hash, rename the
file with its version (and the page's reference), and run `scripts/build-deps`.
