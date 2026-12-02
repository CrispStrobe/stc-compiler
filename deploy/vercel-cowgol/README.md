# Cowgol application compiler on Vercel

On x86-64 Linux, use the same pinned Cowgol source and prewarmed SDK
as the [dedicated Linux service](../../README.md#run-cowgol-wasm-as-a-dedicated-linux-service).
The bundle producer uses Emscripten 3.1.25, its Node 14.18.2 distribution,
and locally built static Cowgol bootstrap stages. Pass LLVM and Binaryen
license notices matching the Emscripten SDK in a directory with files named
`LLVM` and `BINARYEN`. Use a fresh scratch directory.

```sh
scripts/package-cowgol-wasm-sdk.sh "$scratch" "$emsdk" "$cowgol" "$em_cache" "$notices"
```

Stage a dedicated Vercel project from the resulting tar.xz. Use the SHA-256
printed by the producer and a destination that does not yet exist.

```sh
python3 deploy/vercel-cowgol/stage.py "$archive" "$destination" --sha256 "$archive_sha256"
```

The staging command copies the compiler service and the Python modules it
imports. It verifies the copied archive before writing the digest consumed by
the app. Vercel builds the staged `app.py`, which serves `/health` and `/compile` using
the existing Cowgol application service. The shared board compiler lives
under `compiler_runtime/` so Vercel discovers the dedicated app.

The bundled SDK keeps the cache frozen. Each compile runs in a temporary
directory with a 25-second deadline. The three MiB raw Wasm limit leaves
room for Base64 and diagnostics within the Vercel response limit.

Use the staging directory as the project root. Once it is linked to the
dedicated compiler project, deploy a preview and test the returned URL.

```sh
cd "$destination"
vercel deploy
```

Vercel treats a new project's first deployment as production. To create a
production candidate without promoting configured domains, use the following
command in the dedicated project. [Vercel CLI deploy reference](https://vercel.com/docs/cli/deploy#skip-domain)

```sh
cd "$destination"
vercel deploy --prod --skip-domain
```

Use the returned HTTPS URL to run the [execution probe](../../scripts/test-cowgol-wasm-http.py)
before using its `/compile` endpoint in a Brickwright build.

The [protected Vercel candidate](https://vercel.com/crispstrobes-projects/brickwright-cowgol-wasm/Ewm3D22aSyeogM3RyCjomkyD8uRm)
was built with Python 3.12 and the 74,420,372-byte archive identified by
SHA-256 `8f32985358b2112ca55db4cd0f46a7134f3bb772e6af1cb858c7e887e6497556`.
The HTTP probe compiled and executed both profiles and checked compiler
diagnostics. Its Wasm outputs matched the installed Linux SDK byte for byte.
An authenticated OPTIONS request with an opaque origin passed CORS.
Brickwright's Chromium test used a loopback relay authenticated through the
Vercel CLI. It verified Controller output and canvas pixels, byte-identical
downloads and reopening, source diagnostics, and cancellation in the editor.

The [source refresh](https://vercel.com/crispstrobes-projects/brickwright-cowgol-wasm/54E6Jao8fApCCyaKwQ42eVjKwG4t)
uses Cowgol `303f8ea80d27953764f274d5ff1ae907d2779431` and Emscripten 3.1.25.
Its Linux SDK archive is 74,426,716 bytes, SHA-256
`ffd4c362a88a8aedde49dfe059efbe0d7b729e4ffb3503525cf0c7da6b0693f9`.
All five SDK tests passed on Linux from the extracted archive. Both HTTPS
execution probes produced the same Wasm bytes as the previous deployment.
