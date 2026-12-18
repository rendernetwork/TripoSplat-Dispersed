# TripoSplat on Dispersed

Turn a folder of still images into Gaussian splats on a remote GPU. After one-time setup on Windows, put images in `inbox` and double-click **Run Dispersed.bat**. The launcher uploads the batch, runs the TripoSplat T2 preset, returns verified exports to `output`, and requests worker shutdown. No agent, MCP server, WSL, or local CUDA GPU is required.

**Release candidate.** On December 18, 2026, a clean portable Windows launcher with legacy rc.2 settings selected a dual RTX 4090 node, processed two images in parallel, recovered both verified PLY and SPLAT pairs, and confirmed shutdown. The settled charge was EUR 0.03.

## Get started

1. Download the [Windows launcher ZIP](https://github.com/rendernetwork/TripoSplat-Dispersed/releases).
2. Extract the ZIP to a writable local folder. Install 64-bit Python 3.11 or newer and the Windows OpenSSH Client.
3. Double-click **Run Dispersed.bat**. The first run opens the [Dispersed Console](https://console.dispersed.com/keys) and guides you through setup. Sign in with OTOY, create a Compute Consumer API key with Compute Offers Read enabled, and enter the key pair and your public IPv4 address. The launcher keeps the credentials outside the project folder and protects the secret with Windows DPAPI.
4. Put a PNG, JPG, JPEG, WebP, or BMP you have permission to process in `inbox`. Double-click **Preview Inbox.bat** to verify the inputs and selection settings before submitting.
5. Double-click **Run Dispersed.bat**. Keep the PC awake and connected until the launcher confirms worker shutdown. Open the new folder under `output` to find one PLY, SPLAT, conditioning WebP, and validation record per verified image.

The controller automatically chooses an available NVIDIA GPU configuration with at least 12 GiB VRAM per GPU and sufficient RAM and storage. It ranks compatible offers by estimated batch throughput and starts one independent image worker per GPU (up to four on a single node by default). The model and T2 settings are the same on all workers. GPU speed and availability vary.

There is no default hourly price ceiling. The launcher displays the quoted rate before starting, waits up to two minutes for compatible capacity if necessary, and keeps the existing 90-minute controller window. The Console ledger records the actual charge. Run `Run Dispersed.bat -Quote` from a command prompt to see live GPU options without submitting a job.

**Updating from v0.1.0-rc.2:** extract the new ZIP into a new folder. Your saved Windows API credentials and SSH settings are reused, and the old default RTX 3090 pin and 0.20/hour ceiling are migrated automatically. Copy pending images into the new `inbox`. To set an optional maximum hourly rate or GPU preference, edit `%LOCALAPPDATA%\Dispersed Artist Toolkit\triposplat.json` using `max_hourly_rate_usd` (number, or `null` for no ceiling) and `gpu_label` (model name, or `null` for automatic selection). Set `selection_version` to `2` when explicitly requesting a GPU model.

**Keep an eye on shutdown.** A persistent worker can continue billing if your PC powers off or loses its connection. After reconnecting, open **Stop Dispersed.bat** from the same toolkit folder. If it cannot confirm shutdown, stop the job in the Dispersed Console. The controller logs the job ID under `processing`.

- [First-run tutorial](docs/tutorial.md)
- [One-time sign-in and saved credentials](docs/authentication.md)
- [Source and third-party notices](docs/source-and-notices.md)
- [Dispersed API key documentation](https://docs.dispersed.com/api-key)
