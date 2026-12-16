# TripoSplat on Dispersed

Turn a folder of still images into Gaussian splats on a remote GPU. After one-time setup on Windows, put images in `inbox` and double-click **Run Dispersed.bat**. The launcher uploads the batch, runs the TripoSplat T2 preset, returns verified exports to `output`, and requests worker shutdown. No agent, MCP server, WSL, or local CUDA GPU is required.

**Release candidate.** An earlier Windows prototype processed and recovered one image on Dispersed. This portable build has been tested offline from a freshly extracted and moved Windows folder. A connected end-to-end test of this exact build is pending.

## Get started

1. Download the [Windows launcher ZIP](https://github.com/rendernetwork/TripoSplat-Dispersed/releases/tag/v0.1.0-rc.2).
2. Extract the ZIP to a writable local folder. Install 64-bit Python 3.11 or newer and the Windows OpenSSH Client.
3. Double-click **Run Dispersed.bat**. The first run opens the [Dispersed Console](https://console.dispersed.com/keys) and guides you through setup. Sign in with OTOY, create a Compute Consumer API key, and enter the key pair and your public IPv4 address. The launcher keeps the credentials outside the project folder and protects the secret with Windows DPAPI.
4. Put a PNG, JPG, JPEG, WebP, or BMP you have permission to process in `inbox`. Double-click **Preview Inbox.bat** to see the selection and rate ceiling before submitting.
5. Double-click **Run Dispersed.bat**. Keep the PC awake and connected until the launcher confirms worker shutdown. Open the new folder under `output` to find one PLY, SPLAT, conditioning WebP, and validation record per verified image.

The controller requests one NVIDIA RTX 3090, 16 GB RAM, and 24 GB storage. The default offer ceiling is €0.20 per hour, and the controller window is 90 minutes. The Console ledger records the actual charge.

**Keep an eye on shutdown.** A persistent worker can continue billing if your PC powers off or loses its connection. After reconnecting, open **Stop Dispersed.bat** from the same toolkit folder. If it cannot confirm shutdown, stop the job in the Dispersed Console. The controller logs the job ID under `processing`.

- [First-run tutorial](docs/tutorial.md)
- [One-time sign-in and saved credentials](docs/authentication.md)
- [Source and third-party notices](docs/source-and-notices.md)
- [Dispersed API key documentation](https://docs.dispersed.com/api-key)
